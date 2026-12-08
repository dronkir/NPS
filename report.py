"""
Отчёт по результатам NPS-обзвона.

Подключается к дашборду (app.py):

    from registry import current_scope_keys
    from report import init_report
    init_report(app, DB_PATH, BASE_DIR / "clinics.json", scope=current_scope_keys)

Эндпоинты:

    GET /api/report/filters   — значения для выпадающих списков
    GET /api/report           — строки отчёта + итоги + разбивка
    GET /api/report.csv       — тот же отчёт целиком, CSV для Excel

Параметры /api/report и /api/report.csv:

    campaign   primary (по умолчанию, текущий отчёт) | secondary | all
    mode       patient | specialization | network | city |
               group | clinic | doctor
    q          текст поиска по ФИО (patient, doctor)
    value      выбранное значение (specialization, city, group, clinic)
    date_from  YYYY-MM-DD, дата визита «с»
    date_to    YYYY-MM-DD, дата визита «по»
    answered   1 — только состоявшиеся разговоры (по умолчанию), 0 — все
    sort       date_desc | date_asc | patient | doctor |
               clinic_score | doctor_score |
               clinic_low | clinic_high | doctor_low | doctor_high
               (по клинике/врачу: строки сгруппированы по адресу/врачу)
    limit, offset — постранично (только JSON)

Город и группа клиник берутся из справочника clinics.json:
в данных 1С их нет. Клиника опознаётся по адресу из calls.address,
а если его нет — по results.address (там бывает читаемый адрес
из Robovoice, поэтому name из справочника тоже работает как синоним).

Разграничение доступа: scope() возвращает None (вся сеть) или набор
свёрнутых адресов разрешённых клиник — все запросы отчёта, включая
списки фильтров и CSV, ограничиваются этим набором.
"""

import csv
import io
import json
import logging
import re
import sqlite3
import threading
from contextlib import closing
from datetime import date
from pathlib import Path

from flask import Blueprint, Response, jsonify, request


logger = logging.getLogger(__name__)

bp = Blueprint("report", __name__)

NONE_VALUE = "__none__"          # «не указан» в фильтрах
DUPLICATE_MARKER = "DUBL"        # звонка не было — в отчёт не берём

# Обзвоны: первичные (регулярный, из регистра 1С) и вторичные
# (ручной, app.secondary_campaign). Признак — calls.campaign.
CAMPAIGNS = {
    "primary": "Текущий (первичные)",
    "secondary": "Вторичные",
    "all": "Общий",
}
DEFAULT_CAMPAIGN = "primary"

MODES = (
    "patient", "specialization", "network",
    "city", "group", "clinic", "doctor",
)

# Чем детализировать итоги в каждом режиме.
BREAKDOWN_BY = {
    "network": ("city", "Город"),
    "city": ("clinic_name", "Клиника"),
    "group": ("clinic_name", "Клиника"),
    "clinic": ("doctor_name", "Врач"),
    "specialization": ("doctor_name", "Врач"),
    "doctor": ("clinic_name", "Клиника"),
}

_state = {"db_path": None, "directory_path": None, "scope": None}


# ============================================================
# Кириллица в SQLite
# ============================================================

def ru_fold(value):
    """
    Ключ для поиска и сортировки: регистр не важен, Ё = Е,
    лишние пробелы схлопнуты.
    """

    if value is None:
        return ""

    text = str(value).casefold().replace("ё", "е")

    return re.sub(r"\s+", " ", text).strip()


def _collate_ru(left, right):
    a, b = ru_fold(left), ru_fold(right)

    # Пустые значения — в конец списка.
    if not a or not b:
        return (a == "") - (b == "")

    return (a > b) - (a < b)


def _fio(*parts):
    return " ".join(
        str(part).strip() for part in parts if part and str(part).strip()
    )


def _like_pattern(text):
    escaped = (
        ru_fold(text)
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )

    return f"%{escaped}%"


# ============================================================
# Справочник клиник (clinics.json)
# ============================================================

class ClinicDirectory:
    """
    Читает clinics.json и перечитывает его при изменении файла.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._mtime = None
        self._entries = []

    def entries(self, path):
        path = Path(path)

        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            logger.warning("Справочник клиник не найден: %s", path)
            return []

        with self._lock:
            if mtime != self._mtime:
                self._entries = self._load(path)
                self._mtime = mtime

            return self._entries

    @staticmethod
    def _load(path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.exception("Не удалось прочитать %s", path)
            return []

        entries = []

        for item in data.get("clinics", []):
            clinic_id = (item.get("address_1c") or "").strip()

            if not clinic_id:
                continue

            name = (item.get("name") or "").strip() or clinic_id
            city = (item.get("city") or "").strip()
            group = (item.get("group") or "").strip()

            keys = {ru_fold(clinic_id), ru_fold(name)}
            keys.update(ru_fold(alias) for alias in item.get("aliases") or [])

            for key in keys:
                if key:
                    entries.append((key, clinic_id, name, city, group))

        logger.info("Справочник клиник загружен: %s записей", len(entries))

        return entries


_directory = ClinicDirectory()


# ============================================================
# Подключение
# ============================================================

def _connect():
    connection = sqlite3.connect(_state["db_path"], timeout=30)
    connection.row_factory = sqlite3.Row

    connection.create_function("ru_fold", 1, ru_fold, deterministic=True)
    connection.create_function("fio", 3, _fio, deterministic=True)
    connection.create_collation("RU", _collate_ru)

    connection.execute("PRAGMA busy_timeout = 30000")

    # Справочник — во временную таблицу, чтобы фильтровать в SQL.
    connection.execute(
        """
        CREATE TEMP TABLE clinic_dir (
            key          TEXT PRIMARY KEY,
            clinic_id    TEXT,
            clinic_name  TEXT,
            city         TEXT,
            clinic_group TEXT
        )
        """
    )

    connection.executemany(
        "INSERT OR IGNORE INTO clinic_dir VALUES (?, ?, ?, ?, ?)",
        _directory.entries(_state["directory_path"]),
    )

    return connection


def _has_table(connection, name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone() is not None


def has_campaign_column(connection):
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(calls)")}
    except sqlite3.Error:
        return False

    return "campaign" in columns


def campaign_filter(connection, campaign=DEFAULT_CAMPAIGN, call_id="call_id"):
    """
    SQL-условие «звонок относится к обзвону campaign» для запросов
    по results. Используется дашбордом и реестром: там показываются
    только первичные, как до появления вторичного обзвона.
    """

    if campaign == "all":
        return "1 = 1"

    if not has_campaign_column(connection):
        # Столбца ещё нет — значит, вторичных звонков не было.
        return "1 = 1" if campaign == "primary" else "0 = 1"

    op = "IN" if campaign == "secondary" else "NOT IN"

    return f"{call_id} {op} (SELECT id FROM calls WHERE campaign = 'secondary')"


def _base_sql(connection):
    """
    Одна строка = один обработанный звонок со всеми полями отчёта.
    """

    if _has_table(connection, "robovoice_dialogs"):
        dialog_join = """
            LEFT JOIN (
                SELECT call_id, MAX(id) AS id
                FROM robovoice_dialogs
                GROUP BY call_id
            ) ld ON ld.call_id = r.call_id
            LEFT JOIN robovoice_dialogs rd ON rd.id = ld.id
        """
        dialog_col = "rd.dialogs_json"
    else:
        dialog_join = ""
        dialog_col = "NULL"

    if _has_table(connection, "calls"):
        calls_join = "LEFT JOIN calls c ON c.id = r.call_id"
        raw_address = "COALESCE(NULLIF(TRIM(c.address), ''), r.address)"
    else:
        calls_join = ""
        raw_address = "r.address"

    if calls_join and has_campaign_column(connection):
        campaign_col = "COALESCE(NULLIF(c.campaign, ''), 'primary')"
    else:
        campaign_col = "'primary'"

    return f"""
        SELECT
            r.call_id,
            r.appointment_at,
            date(r.appointment_at)                     AS visit_date,

            fio(r.patient_last_name, r.patient_first_name,
                r.patient_middle_name)                 AS patient_name,
            r.phone,

            COALESCE(NULLIF(TRIM(r.reason), ''), '')   AS specialization,

            {raw_address}                              AS raw_address,
            COALESCE(d.clinic_id, {raw_address}, '')   AS clinic_id,
            COALESCE(d.clinic_name, {raw_address}, '') AS clinic_name,
            COALESCE(d.city, '')                       AS city,
            COALESCE(d.clinic_group, '')               AS clinic_group,

            r.doctor_key,
            fio(r.doctor_last_name, r.doctor_first_name,
                r.doctor_middle_name)                  AS doctor_name,
            r.doctor_position,

            r.clinic_score,
            r.doctor_score,

            COALESCE(NULLIF(TRIM(r.response), ''),
                     NULLIF(TRIM(r.additional_comment), ''),
                     '')                               AS comment,

            r.is_human_answered,
            r.call_result,
            r.status_call,

            {campaign_col}                             AS campaign,

            {dialog_col}                               AS dialogs_json

        FROM results r
        {calls_join}
        LEFT JOIN temp.clinic_dir d
               ON d.key = ru_fold({raw_address})
        {dialog_join}
    """


# ============================================================
# Разграничение доступа
# ============================================================

def scope_condition(params):
    """
    Условие «только клиники пользователя» для выборки из _base_sql.
    Пустая строка — ограничений нет.
    """

    provider = _state.get("scope")
    keys = provider() if provider else None

    if keys is None:
        return ""

    if not keys:
        return "0"

    params.extend(sorted(keys))

    return f"ru_fold(raw_address) IN ({', '.join('?' for _ in keys)})"


# ============================================================
# Фильтры
# ============================================================

class BadRequest(ValueError):
    pass


def _parse_date(value, name):
    value = (value or "").strip()

    if not value:
        return None

    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise BadRequest(f"{name}: ожидается дата YYYY-MM-DD")


def _equals(column, value, params):
    if value == NONE_VALUE:
        return f"COALESCE({column}, '') = ''"

    params.append(value)

    return f"{column} = ?"


def build_where(args):
    mode = (args.get("mode") or "network").strip()

    if mode not in MODES:
        raise BadRequest(f"Неизвестный режим отчёта: {mode}")

    q = (args.get("q") or "").strip()
    value = (args.get("value") or "").strip()

    conditions = [
        f"COALESCE(call_result, '') <> '{DUPLICATE_MARKER}'",
    ]
    params = []

    scope = scope_condition(params)
    if scope:
        conditions.append(scope)

    campaign = read_campaign(args)

    if campaign != "all":
        conditions.append("campaign = ?")
        params.append(campaign)

    if args.get("answered", "1") != "0":
        conditions.append("is_human_answered = 1")

    date_from = _parse_date(args.get("date_from"), "date_from")
    date_to = _parse_date(args.get("date_to"), "date_to")

    if date_from:
        conditions.append("visit_date >= ?")
        params.append(date_from)

    if date_to:
        conditions.append("visit_date <= ?")
        params.append(date_to)

    if mode == "patient" and q:
        conditions.append("ru_fold(patient_name) LIKE ? ESCAPE '\\'")
        params.append(_like_pattern(q))

    elif mode == "doctor" and q:
        conditions.append("ru_fold(doctor_name) LIKE ? ESCAPE '\\'")
        params.append(_like_pattern(q))

    elif mode in ("specialization", "city", "group", "clinic") and value:
        column = {
            "specialization": "specialization",
            "city": "city",
            "group": "clinic_group",
            "clinic": "clinic_id",
        }[mode]

        conditions.append(_equals(column, value, params))

    return mode, " AND ".join(conditions), params


def read_campaign(args):
    campaign = (args.get("campaign") or DEFAULT_CAMPAIGN).strip()

    if campaign not in CAMPAIGNS:
        raise BadRequest(f"Неизвестный обзвон: {campaign}")

    return campaign


# Группировка по клинике / врачу: средняя оценка группы считается
# окном в run_report (group_clinic_avg, group_doctor_avg) по уже
# отфильтрованным строкам. Строки одного адреса (одного врача) идут
# подряд, группы — от худшей к лучшей (или наоборот), внутри группы
# сначала крайние оценки. Группы без оценок — в конце.
_CLINIC_GROUP = "group_clinic_avg IS NULL, group_clinic_avg {dir}, clinic_name COLLATE RU, clinic_id"
_DOCTOR_GROUP = "group_doctor_avg IS NULL, group_doctor_avg {dir}, doctor_name COLLATE RU, doctor_key"

SORTS = {
    "date_desc": "appointment_at DESC, call_id DESC",
    "date_asc": "appointment_at ASC, call_id ASC",
    "patient": "patient_name COLLATE RU ASC, appointment_at DESC",
    "doctor": "doctor_name COLLATE RU ASC, appointment_at DESC",
    "clinic_score": "clinic_score IS NULL, clinic_score ASC, appointment_at DESC",
    "doctor_score": "doctor_score IS NULL, doctor_score ASC, appointment_at DESC",
    "clinic_low": _CLINIC_GROUP.format(dir="ASC")
        + ", clinic_score IS NULL, clinic_score ASC, appointment_at DESC",
    "clinic_high": _CLINIC_GROUP.format(dir="DESC")
        + ", clinic_score IS NULL, clinic_score DESC, appointment_at DESC",
    "doctor_low": _DOCTOR_GROUP.format(dir="ASC")
        + ", doctor_score IS NULL, doctor_score ASC, appointment_at DESC",
    "doctor_high": _DOCTOR_GROUP.format(dir="DESC")
        + ", doctor_score IS NULL, doctor_score DESC, appointment_at DESC",
}

DEFAULT_SORT = {
    "patient": "patient",
    "doctor": "doctor",
}


def build_order(mode, args):
    sort = (args.get("sort") or "").strip() or DEFAULT_SORT.get(mode, "date_desc")

    return SORTS.get(sort, SORTS["date_desc"])


# ============================================================
# Транскрибация
# ============================================================

BOT_ROLES = {"bot", "robot", "assistant", "ai", "operator", "робот", "бот"}
HUMAN_ROLES = {
    "human", "user", "client", "customer", "abonent", "subscriber",
    "patient", "пациент", "абонент", "клиент",
}
SYSTEM_ROLES = {"system", "event", "service"}

TEXT_KEYS = ("text", "message", "phrase", "utterance", "content", "value")
ROLE_KEYS = ("role", "speaker", "author", "from", "type", "who", "sender")


def _speaker(item):
    if item.get("isBot") is True:
        return "Робот"

    if item.get("isBot") is False:
        return "Пациент"

    for key in ROLE_KEYS:
        role = str(item.get(key) or "").strip().lower()

        if not role:
            continue

        if role in BOT_ROLES:
            return "Робот"

        if role in HUMAN_ROLES:
            return "Пациент"

        if role in SYSTEM_ROLES:
            return None

        return role

    return ""


def format_transcript(dialogs_json):
    """
    Robovoice отдаёт диалог списком реплик. Точный формат полей
    у разных версий сценария отличается, поэтому разбираем мягко.
    """

    if not dialogs_json:
        return ""

    try:
        dialogs = json.loads(dialogs_json)
    except (TypeError, ValueError):
        return str(dialogs_json)

    if not isinstance(dialogs, list):
        return ""

    lines = []

    for item in dialogs:
        if isinstance(item, str):
            lines.append(item.strip())
            continue

        if not isinstance(item, dict):
            continue

        text = next(
            (str(item[key]).strip() for key in TEXT_KEYS
             if item.get(key) not in (None, "")),
            "",
        )

        if not text:
            continue

        speaker = _speaker(item)

        if speaker is None:
            lines.append(f"[{text}]")
        elif speaker:
            lines.append(f"{speaker}: {text}")
        else:
            lines.append(text)

    return "\n".join(lines)


# ============================================================
# Итоги
# ============================================================

def _nps(column):
    """
    NPS = %промоутеров (9–10) − %критиков (0–6) среди ответивших.
    """

    return f"""
        CASE WHEN COUNT({column}) = 0 THEN NULL ELSE
            ROUND(
                100.0 * (
                    SUM(CASE WHEN {column} >= 9 THEN 1 ELSE 0 END)
                  - SUM(CASE WHEN {column} <= 6 THEN 1 ELSE 0 END)
                ) / COUNT({column})
            )
        END
    """


AGGREGATES = f"""
    COUNT(*)                         AS total,
    COUNT(clinic_score)              AS clinic_count,
    ROUND(AVG(clinic_score), 2)      AS clinic_average,
    {_nps("clinic_score")}           AS clinic_nps,
    COUNT(doctor_score)              AS doctor_count,
    ROUND(AVG(doctor_score), 2)      AS doctor_average,
    {_nps("doctor_score")}           AS doctor_nps,
    COUNT(NULLIF(comment, ''))       AS comment_count
"""


# ============================================================
# Сборка отчёта
# ============================================================

def _row_out(row):
    data = dict(row)
    data["transcript"] = format_transcript(data.pop("dialogs_json"))

    return data


def run_report(args, paged=True):
    mode, where, params = build_where(args)
    order = build_order(mode, args)

    with closing(_connect()) as connection:
        base = _base_sql(connection)

        summary = connection.execute(
            f"SELECT {AGGREGATES} FROM ({base}) WHERE {where}",
            params,
        ).fetchone()

        sql = f"""
            SELECT * FROM (
                SELECT *,
                    AVG(clinic_score) OVER (PARTITION BY clinic_id)
                        AS group_clinic_avg,
                    AVG(doctor_score) OVER (
                        PARTITION BY COALESCE(NULLIF(doctor_key, ''), doctor_name))
                        AS group_doctor_avg
                FROM ({base})
                WHERE {where}
            )
            ORDER BY {order}
        """
        row_params = list(params)

        limit = offset = None

        if paged:
            limit = _int(args.get("limit"), 100, 1, 1000)
            offset = _int(args.get("offset"), 0, 0, 10**9)
            sql += " LIMIT ? OFFSET ?"
            row_params += [limit, offset]

        rows = [_row_out(row) for row in connection.execute(sql, row_params)]

        breakdown = None

        if mode in BREAKDOWN_BY:
            column, title = BREAKDOWN_BY[mode]

            breakdown = {
                "title": title,
                "rows": [
                    dict(row) for row in connection.execute(
                        f"""
                        SELECT {column} AS name, {AGGREGATES}
                        FROM ({base})
                        WHERE {where}
                        GROUP BY {column}
                        ORDER BY {column} COLLATE RU
                        """,
                        params,
                    )
                ],
            }

    return {
        "mode": mode,
        "campaign": read_campaign(args),
        "summary": dict(summary),
        "breakdown": breakdown,
        "rows": rows,
        "limit": limit,
        "offset": offset,
    }


def _int(value, default, low, high):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default

    return max(low, min(high, number))


# ============================================================
# HTTP
# ============================================================

@bp.errorhandler(BadRequest)
def _bad_request(exc):
    return jsonify({"error": str(exc)}), 400


@bp.get("/api/report/filters")
def report_filters():
    with closing(_connect()) as connection:
        base = _base_sql(connection)
        campaign = read_campaign(request.args)
        campaign_sql = "" if campaign == "all" else f"AND campaign = '{campaign}'"

        # Только клиники пользователя.
        params = []
        access = scope_condition(params)
        access_sql = f"AND {access}" if access else ""

        scope = f"""
            FROM ({base})
            WHERE COALESCE(call_result, '') <> '{DUPLICATE_MARKER}'
            {campaign_sql}
            {access_sql}
        """

        def distinct(column):
            return [
                row[0] for row in connection.execute(
                    f"SELECT DISTINCT {column} {scope} "
                    f"ORDER BY {column} COLLATE RU",
                    params,
                )
            ]

        clinics = [
            dict(row) for row in connection.execute(
                f"""
                SELECT clinic_id AS id, clinic_name AS name,
                       city, clinic_group AS "group", COUNT(*) AS total
                {scope}
                GROUP BY clinic_id
                ORDER BY city COLLATE RU, clinic_name COLLATE RU
                """,
                params,
            )
        ]

        dates = connection.execute(
            f"SELECT MIN(visit_date), MAX(visit_date) {scope}",
            params,
        ).fetchone()

        return jsonify({
            "none_value": NONE_VALUE,
            "campaigns": CAMPAIGNS,
            "cities": distinct("city"),
            "groups": distinct("clinic_group"),
            "specializations": distinct("specialization"),
            "doctors": [name for name in distinct("doctor_name") if name],
            "clinics": clinics,
            "date_min": dates[0],
            "date_max": dates[1],
        })


@bp.get("/api/report")
def report_json():
    return jsonify(run_report(request.args, paged=True))


CSV_COLUMNS = (
    ("patient_name", "Пациент"),
    ("campaign_title", "Обзвон"),
    ("visit_date", "Дата визита"),
    ("city", "Город"),
    ("specialization", "Причина обращения"),
    ("clinic_name", "Клиника"),
    ("clinic_score", "Оценка клиники"),
    ("doctor_name", "ФИО врача"),
    ("doctor_score", "Оценка врача"),
    ("comment", "Комментарий пациента"),
    ("transcript", "Транскрибация диалога"),
)


def _csv_cell(value):
    if value is None:
        return ""

    text = str(value)

    # Защита от выполнения формул при открытии в Excel.
    if text[:1] in ("=", "+", "@", "\t", "\r"):
        text = "'" + text

    return text


@bp.get("/api/report.csv")
def report_csv():
    report = run_report(request.args, paged=False)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL)

    writer.writerow([title for _, title in CSV_COLUMNS])

    for row in report["rows"]:
        row["campaign_title"] = (
            "Вторичные" if row.get("campaign") == "secondary" else "Первичные"
        )
        writer.writerow([_csv_cell(row.get(key)) for key, _ in CSV_COLUMNS])

    filename = (
        f"nps_report_{report['campaign']}_{report['mode']}_"
        f"{date.today().isoformat()}.csv"
    )

    return Response(
        # BOM — чтобы Excel сразу открыл кириллицу правильно.
        "\ufeff" + buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def init_report(app, db_path, directory_path, scope=None):
    """
    scope — функция без аргументов: None (вся сеть) или набор
    свёрнутых адресов клиник, доступных текущему пользователю.
    """

    _state["db_path"] = str(db_path)
    _state["directory_path"] = str(directory_path)
    _state["scope"] = scope

    app.register_blueprint(bp)