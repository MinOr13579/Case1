# -*- coding: utf-8 -*-
import pandas as pd
import io
import sys
import os
import csv

FILE = "students.csv"
OUT = "anomalies.csv"

SNAPSHOT = pd.Timestamp("2026-07-01 00:00:00")

STAGE_RU = {
    "check": "Проверка заявки",
    "manager": "Согласование руководителем",
    "budget": "Согласование бюджета",
    "legal": "Юридический этап",
    "execution": "Исполнение заявки",
    "rework": "Доработка заявки",
    "audit": "Внеплановая проверка",
    "registration": "Регистрация заявки",
    "completion": "Завершение",
    "other": "Другой этап",
}

ALLOWED_EVENT_TYPES = {
    "process_started",
    "automatic_completed",
    "task_created",
    "task_completed",
    "process_completed",
}

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def sval(x):
    if pd.isna(x):
        return ""
    return str(x).strip()


def stage_key(act):
    a = sval(act).lower()
    if "регистрац" in a:
        return "registration"
    if "доработ" in a:
        return "rework"
    if "проверка заявки" in a:
        return "check"
    if "руковод" in a:
        return "manager"
    if "бюджет" in a:
        return "budget"
    if any(w in a for w in ("юрид", "юрист", "прав", "договор", "legal")):
        return "legal"
    if "исполнен" in a:
        return "execution"
    if "аудит" in a or "внеплан" in a:
        return "audit"
    if "завершен" in a or "завершение" in a:
        return "completion"
    return "other"


def expected_roles(act):
    sk = stage_key(act)
    return {
        "check": {"specialist"},
        "manager": {"manager"},
        "budget": {"finance"},
        "legal": {"legal"},
        "execution": {"procurement"},
        "rework": {"requester"},
        "audit": {"auditor"},
    }.get(sk, set())


def working_minutes(start, end):
    if pd.isna(start) or pd.isna(end):
        return None
    if end <= start:
        return 0.0

    total = 0.0
    d = start.normalize()
    end_d = end.normalize()

    while d <= end_d:
        if d.weekday() < 5:
            ws = d + pd.Timedelta(hours=9)
            we = d + pd.Timedelta(hours=18)
            a = max(start, ws)
            b = min(end, we)
            if b > a:
                total += (b - a).total_seconds() / 60.0
        d += pd.Timedelta(days=1)

    return total


def robust_threshold(vals):
    if len(vals) < 8:
        return None, len(vals)

    s = pd.Series(vals, dtype="float64")
    q1 = s.quantile(0.25)
    q3 = s.quantile(0.75)
    med = s.median()
    iqr = q3 - q1

    th = q3 + 3.0 * iqr if iqr > 0 else med * 2.5
    if th <= med:
        th = med * 2.5
    if th <= 0:
        return None, len(vals)

    return float(th), len(vals)


def read_clean_csv(path):
    with open(path, encoding="utf-8-sig") as fh:
        raw = fh.read()

    lines = [ln for ln in raw.splitlines() if ln.strip()]
    header = lines[0]
    ncols = header.count(",") + 1

    valid = [header]
    dropped = 0
    for ln in lines[1:]:
        if ln.count(",") == ncols - 1:
            valid.append(ln)
        else:
            dropped += 1

    df = pd.read_csv(io.StringIO("\n".join(valid)), dtype=str, keep_default_na=False)

    for c in [
        "ProcessInstanceId", "EventId", "EventType", "ActivityId", "ActivityName",
        "TaskId", "Timestamp", "UserId", "Role", "Status", "Result",
        "RequestType", "TemplateVersion"
    ]:
        if c in df.columns:
            df[c] = df[c].replace("", pd.NA)

    df["Timestamp_raw"] = df["Timestamp"].copy()
    df["Timestamp"] = pd.to_datetime(df["Timestamp"], utc=True, errors="coerce")
    df["Timestamp"] = df["Timestamp"].dt.tz_convert("Europe/Moscow").dt.tz_localize(None)
    df["EventIndex"] = pd.to_numeric(df["EventIndex"], errors="coerce")
    df["Amount"] = pd.to_numeric(df["Amount"], errors="coerce")

    df = df.sort_values(
        ["ProcessInstanceId", "EventIndex", "Timestamp"],
        kind="mergesort",
        na_position="last"
    )

    return df, dropped


def main():
    if not os.path.exists(FILE):
        print("Не найден файл:", FILE)
        return

    df, dropped = read_clean_csv(FILE)

    if dropped:
        print("# отброшено строк с битым числом полей:", dropped)
        print()

    # Есть ли в данных вообще юридический этап или роль legal
    stage_keys_all = set(df["ActivityName"].dropna().map(stage_key))
    roles_all = set(df["Role"].dropna().astype(str))
    legal_exists = ("legal" in stage_keys_all) or ("legal" in roles_all)

    anomalies = []
    seen = set()
    auditor_processes = set()

    def add(pid, atype, explanation):
        pid_s = sval(pid)
        if not pid_s:
            return
        explanation = str(explanation).replace("\n", " ").replace("\r", " ")
        key = (pid_s, str(atype), explanation)
        if key not in seen:
            seen.add(key)
            anomalies.append(key)

    # Некорректные Timestamp
    for _, r in df[df["Timestamp"].isna()].iterrows():
        add(
            r.get("ProcessInstanceId"),
            "Некорректное время события",
            f"Timestamp не разобран: {sval(r.get('Timestamp_raw'))}"
        )

    # Дубли EventId
    dup_event = df[df["EventId"].notna() & df.duplicated("EventId", keep=False)]
    for _, r in dup_event.iterrows():
        add(
            r.get("ProcessInstanceId"),
            "Дублирование EventId",
            f"EventId {sval(r.get('EventId'))[:8]} встречается несколько раз"
        )

    # TaskId между процессами
    task_created_global = {}
    for _, r in df[df["EventType"] == "task_created"].iterrows():
        tid = sval(r.get("TaskId"))
        if tid:
            task_created_global.setdefault(tid, []).append(r)

    for tid, rows in task_created_global.items():
        pids = sorted(set(sval(r.get("ProcessInstanceId")) for r in rows))
        if len(pids) > 1:
            for pid in pids:
                add(
                    pid,
                    "Дублирование TaskId между процессами",
                    f"TaskId {tid[:8]} встречается в процессах: {len(pids)}"
                )

    # Статистика длительности
    completed_first = {}
    tcomp_all = df[df["EventType"] == "task_completed"].sort_values(
        ["ProcessInstanceId", "EventIndex", "Timestamp"],
        kind="mergesort"
    )
    for _, r in tcomp_all.iterrows():
        tid = sval(r.get("TaskId"))
        if tid and tid not in completed_first:
            completed_first[tid] = r

    stats_stage_req = {}
    stats_stage = {}
    stats_all = []

    for tid, r in completed_first.items():
        created_rows = task_created_global.get(tid)
        if not created_rows:
            continue
        c = created_rows[0]
        t0 = c.get("Timestamp")
        t1 = r.get("Timestamp")
        if pd.isna(t0) or pd.isna(t1) or t1 < t0:
            continue
        wm = working_minutes(t0, t1)
        if wm is None:
            continue

        stage = sval(c.get("ActivityName")) or sval(r.get("ActivityName"))
        req = sval(r.get("RequestType")) or sval(c.get("RequestType"))

        stats_stage_req.setdefault((stage, req), []).append(wm)
        stats_stage.setdefault(stage, []).append(wm)
        stats_all.append(wm)

    thr_stage_req = {}
    for k, vals in stats_stage_req.items():
        th, n = robust_threshold(vals)
        if th is not None:
            thr_stage_req[k] = (th, n)

    thr_stage = {}
    for k, vals in stats_stage.items():
        th, n = robust_threshold(vals)
        if th is not None:
            thr_stage[k] = (th, n)

    th_all, n_all = robust_threshold(stats_all)

    def get_threshold(stage, req):
        if (stage, req) in thr_stage_req:
            th, n = thr_stage_req[(stage, req)]
            return th, n, "этап+тип"
        if stage in thr_stage:
            th, n = thr_stage[stage]
            return th, n, "этап"
        if th_all is not None:
            return th_all, n_all, "все задания"
        return None

    for pid, g in df.groupby("ProcessInstanceId", sort=False):
        g = g.sort_values(["EventIndex", "Timestamp"], kind="mergesort")

        unknown_et = g[~g["EventType"].isin(ALLOWED_EVENT_TYPES)]
        if not unknown_et.empty:
            add(
                pid,
                "Неизвестный тип события",
                f"EventType: {unknown_et['EventType'].dropna().unique().tolist()[:5]}"
            )

        ei = g["EventIndex"].dropna()
        if ei.duplicated().any():
            dups = ei[ei.duplicated(keep=False)].unique().tolist()
            add(pid, "Дублирование EventIndex",
                f"Повторяющиеся EventIndex: {dups[:5]}")

        pstart = g[g["EventType"] == "process_started"]
        auto = g[g["EventType"] == "automatic_completed"]
        pcomp = g[g["EventType"] == "process_completed"]

        if pstart.empty:
            add(pid, "Нет события старта процесса",
                "В журнале отсутствует process_started для экземпляра")
        else:
            if len(pstart) > 1:
                add(pid, "Дублирование старта процесса",
                    f"Найдено process_started: {len(pstart)}")
            ps = pstart.iloc[0]
            if sval(ps.get("Role")) != "requester":
                add(pid, "Некорректная роль на старте процесса",
                    f"process_started Role='{sval(ps.get('Role'))}', ожидалось requester")
            if sval(ps.get("Status")) != "exec":
                add(pid, "Некорректный статус старта процесса",
                    f"process_started Status='{sval(ps.get('Status'))}', ожидалось exec")
            if not sval(ps.get("UserId")):
                add(pid, "Нет инициатора на старте процесса",
                    "process_started без UserId")
            if sval(ps.get("Result")):
                add(pid, "Неожиданный Result на старте процесса",
                    f"process_started Result='{sval(ps.get('Result'))}'")
            if pd.notna(ps.get("EventIndex")) and ps.get("EventIndex") != 1:
                add(pid, "process_started не первый по EventIndex",
                    f"EventIndex process_started = {ps.get('EventIndex')}")

        if not pstart.empty and auto.empty:
            add(pid, "Нет автоматической регистрации",
                "После process_started отсутствует automatic_completed")
        if len(auto) > 1:
            add(pid, "Дублирование автоматической регистрации",
                f"Найдено automatic_completed: {len(auto)}")
        if not auto.empty:
            au = auto.iloc[0]
            if sval(au.get("Role")) != "system":
                add(pid, "Некорректная роль автоматической регистрации",
                    f"automatic_completed Role='{sval(au.get('Role'))}', ожидалось system")
            if sval(au.get("Status")) != "completed":
                add(pid, "Некорректный статус автоматической регистрации",
                    f"automatic_completed Status='{sval(au.get('Status'))}', ожидалось completed")
            if sval(au.get("UserId")):
                add(pid, "У автоматического действия указан UserId",
                    f"automatic_completed UserId='{sval(au.get('UserId'))}'")
            if sval(au.get("Result")):
                add(pid, "Неожиданный Result у автоматического действия",
                    f"automatic_completed Result='{sval(au.get('Result'))}'")
            if not pstart.empty and pd.notna(au.get("EventIndex")) and pd.notna(pstart.iloc[0].get("EventIndex")):
                if au.get("EventIndex") < pstart.iloc[0].get("EventIndex"):
                    add(pid, "Автоматическая регистрация раньше старта",
                        "automatic_completed имеет EventIndex меньше process_started")

        if not pstart.empty:
            ps = pstart.iloc[0]
            start_idx = ps.get("EventIndex")
            start_ts = ps.get("Timestamp")
            if pd.notna(start_idx):
                before_idx = g[(g["EventIndex"] < start_idx) & (g["EventType"] != "process_started")]
                if not before_idx.empty:
                    add(pid, "События раньше старта процесса",
                        f"Найдено событий с EventIndex < старта: {len(before_idx)}")
            if pd.notna(start_ts):
                before_ts = g[(g["Timestamp"] < start_ts) & (g["EventType"] != "process_started")]
                if not before_ts.empty:
                    add(pid, "События раньше старта процесса",
                        f"Найдено событий с Timestamp < старта: {len(before_ts)}")

        comp_res = None
        if len(pcomp) > 1:
            add(pid, "Дублирование завершения процесса",
                f"Найдено process_completed: {len(pcomp)}")

        if not pcomp.empty:
            comp = pcomp.iloc[0]
            comp_ts = comp.get("Timestamp")
            comp_idx = comp.get("EventIndex")
            comp_res = sval(comp.get("Result"))

            if sval(comp.get("Status")) != "done":
                add(pid, "Некорректный статус завершения процесса",
                    f"process_completed Status='{sval(comp.get('Status'))}', ожидалось done")
            if comp_res not in ("fulfilled", "rejected"):
                add(pid, "Некорректный результат завершения процесса",
                    f"process_completed Result='{comp_res}', ожидалось fulfilled/rejected")
            if sval(comp.get("Role")) or sval(comp.get("UserId")):
                add(pid, "У завершения процесса указан исполнитель",
                    f"Role='{sval(comp.get('Role'))}', UserId='{sval(comp.get('UserId'))}'")

            if pd.notna(comp_ts) and comp_ts > SNAPSHOT:
                add(pid, "Событие после среза наблюдения",
                    f"process_completed {comp_ts} позже 01.07.2026 00:00")

            if not pstart.empty:
                start_ts = pstart.iloc[0].get("Timestamp")
                if pd.notna(start_ts) and pd.notna(comp_ts) and comp_ts < start_ts:
                    add(pid, "Завершение раньше старта",
                        f"process_completed {comp_ts} раньше process_started {start_ts}")

            if pd.notna(comp_ts):
                after_ts = g[(g["Timestamp"] > comp_ts) & (g["EventType"] != "process_completed")]
                if not after_ts.empty:
                    add(pid, "События после завершения процесса",
                        f"После process_completed по Timestamp найдено событий: {len(after_ts)}")

            if pd.notna(comp_idx):
                after_idx = g[(g["EventIndex"] > comp_idx) & (g["EventType"] != "process_completed")]
                if not after_idx.empty:
                    add(pid, "События после завершения процесса",
                        f"После process_completed по EventIndex найдено событий: {len(after_idx)}")

        late = g[g["Timestamp"] > SNAPSHOT]
        if not late.empty:
            add(pid, "Событие после среза наблюдения",
                f"Найдено событий после 01.07.2026 00:00: {len(late)}")

        if g["Amount"].isna().any():
            add(pid, "Пропущена сумма заявки", "Есть строки с пустым Amount")
        amounts = pd.to_numeric(g["Amount"], errors="coerce").dropna()
        if not amounts.empty and (amounts <= 0).any():
            add(pid, "Некорректная сумма заявки",
                f"Есть Amount <= 0: {amounts[amounts <= 0].tolist()[:3]}")

        rt_vals = g["RequestType"].dropna().map(sval)
        rt_unique = sorted(set(v for v in rt_vals if v))
        req_type = rt_unique[0] if rt_unique else None
        if len(rt_unique) > 1:
            add(pid, "Разные типы заявки в процессе", f"RequestType: {rt_unique}")
        for v in rt_unique:
            if v not in ("standard", "urgent", "contract"):
                add(pid, "Некорректный тип заявки",
                    f"RequestType='{v}', ожидалось standard/urgent/contract")

        tv_vals = sorted(set(sval(v) for v in g["TemplateVersion"].dropna() if sval(v)))
        for v in tv_vals:
            if v != "1":
                add(pid, "Неожиданная версия шаблона",
                    f"TemplateVersion='{v}', ожидалось 1")

        created = {}
        for _, r in g[g["EventType"] == "task_created"].iterrows():
            tid = sval(r.get("TaskId"))
            if not tid:
                add(pid, "Задание без TaskId",
                    f"task_created без TaskId: {sval(r.get('ActivityName'))}")
                continue
            if tid in created:
                add(pid, "Дублирование task_created",
                    f"TaskId {tid[:8]} создан повторно")
                continue
            created[tid] = r

            if sval(r.get("UserId")) or sval(r.get("Role")):
                add(pid, "У task_created указан исполнитель",
                    f"Этап «{sval(r.get('ActivityName'))}», UserId='{sval(r.get('UserId'))}', Role='{sval(r.get('Role'))}'")
            if sval(r.get("Status")) != "in_progress":
                add(pid, "Некорректный статус task_created",
                    f"Этап «{sval(r.get('ActivityName'))}», Status='{sval(r.get('Status'))}'")

        completed = {}
        tcomp_rows = g[g["EventType"] == "task_completed"].copy()

        for _, r in tcomp_rows.iterrows():
            tid = sval(r.get("TaskId"))
            if not tid:
                add(pid, "Закрытие задания без TaskId",
                    f"task_completed без TaskId: {sval(r.get('ActivityName'))}")
                continue

            if tid in completed:
                add(pid, "Дублирование task_completed",
                    f"TaskId {tid[:8]} закрыт повторно")
                continue
            completed[tid] = r

            act = sval(r.get("ActivityName"))
            role = sval(r.get("Role"))
            res = sval(r.get("Result"))
            status = sval(r.get("Status"))
            sk = stage_key(act)

            if status != "closed":
                add(pid, "Некорректный статус task_completed",
                    f"Этап «{act}» Status='{status}', ожидалось closed")
            if res not in ("accept", "return", "reject"):
                add(pid, "Некорректный результат задания",
                    f"Этап «{act}» Result='{res}', ожидалось accept/return/reject")

            exp = expected_roles(act)
            if exp and role not in exp:
                add(pid, "Несоответствие роли этапу",
                    f"Этап «{act}» закрыт ролью '{role}', ожидалось {sorted(exp)}")

            if res == "reject" and sk != "manager":
                add(pid, "Отказ на нетипичном этапе",
                    f"Этап «{act}» закрыт с reject, по бизнес-процессу отказ инициирует руководитель")
            if res == "return" and sk != "manager":
                add(pid, "Возврат на нетипичном этапе",
                    f"Этап «{act}» закрыт с return, по бизнес-процессу возврат инициирует руководитель")

            if sk == "audit" or role == "auditor":
                auditor_processes.add(str(pid))

            if tid not in created:
                add(pid, "Закрытие задания без создания",
                    f"task_completed TaskId {tid[:8]} без task_created")
                continue

            c = created[tid]
            t0 = c.get("Timestamp")
            t1 = r.get("Timestamp")
            act2 = sval(c.get("ActivityName")) or act

            if pd.notna(t0) and pd.notna(t1):
                if t1 < t0:
                    add(pid, "Задание закрыто раньше создания",
                        f"Этап «{act2}», TaskId {tid[:8]}: {t1} < {t0}")
                else:
                    wm = working_minutes(t0, t1)
                    cal_h = (t1 - t0).total_seconds() / 3600.0
                    cal_d = cal_h / 24.0
                    req = sval(r.get("RequestType")) or sval(c.get("RequestType")) or req_type
                    th_info = get_threshold(act2, req)
                    if th_info is not None and wm is not None:
                        th, n, basis = th_info
                        if wm > th:
                            add(
                                pid,
                                "Аномально долгая длительность этапа",
                                f"Этап «{act2}»: календарно {cal_h:.1f} ч ({cal_d:.1f} д), рабочих {wm:.1f} мин > порог {th:.1f} мин (Q3+3IQR, {basis}, n={n})"
                            )

        for tid, c in created.items():
            if tid in completed:
                continue
            act = sval(c.get("ActivityName"))
            t0 = c.get("Timestamp")

            if not pcomp.empty:
                add(pid, "Незакрытое задание у завершённого процесса",
                    f"TaskId {tid[:8]}, этап «{act}» создан, но не закрыт")

            if pd.notna(t0):
                wm = working_minutes(t0, SNAPSHOT)
                if wm is not None:
                    req = sval(c.get("RequestType")) or req_type
                    th_info = get_threshold(act, req)
                    if th_info is not None:
                        th, n, basis = th_info
                        if wm > th:
                            suffix = "процесс завершён" if not pcomp.empty else "процесс не завершён"
                            add(
                                pid,
                                "Длительное незакрытое задание (нижняя оценка)",
                                f"Этап «{act}»: открыт с {t0}, нижняя оценка рабочих {wm:.1f} мин > порог {th:.1f} мин ({basis}, n={n}); {suffix}"
                            )

        if tcomp_rows.empty:
            continue

        tcomp_rows = tcomp_rows.sort_values(
            ["EventIndex", "Timestamp"], kind="mergesort"
        ).reset_index(drop=True)
        tcomp_rows["_ord"] = range(len(tcomp_rows))
        tcomp_rows["_stage"] = tcomp_rows["ActivityName"].map(stage_key)
        tcomp_rows["_result"] = tcomp_rows["Result"].map(sval)

        returns = tcomp_rows[tcomp_rows["_result"] == "return"]
        rework = tcomp_rows[tcomp_rows["_stage"] == "rework"]
        rejects = tcomp_rows[tcomp_rows["_result"] == "reject"]
        accepts = tcomp_rows[tcomp_rows["_result"] == "accept"]

        if not returns.empty and rework.empty:
            add(pid, "Возврат без этапа доработки",
                f"Есть return ({len(returns)}), но нет завершённой «Доработки заявки»")

        if not rework.empty and returns.empty:
            add(pid, "Доработка без возврата",
                "Есть этап «Доработка заявки», но нет task_completed с Result=return")

        if comp_res == "fulfilled" and not rejects.empty:
            add(pid, "Отказ на задании при успешном завершении",
                f"process_completed=fulfilled, но есть reject на заданиях: {len(rejects)}")

        if comp_res == "rejected" and rejects.empty:
            add(pid, "Отказ процесса без отказа на задании",
                "process_completed=rejected, но task_completed с Result=reject не найден")

        if comp_res == "fulfilled":
            required = ["check", "manager", "budget"]
            if req_type == "contract" and legal_exists:
                required.append("legal")
            required.append("execution")

            positions = {}
            for st in required:
                sub = accepts[accepts["_stage"] == st]
                if sub.empty:
                    add(pid, "Пропущен обязательный этап",
                        f"Для fulfilled не найден accept этапа «{STAGE_RU[st]}»")
                else:
                    positions[st] = sub["_ord"].max()

            vals = [positions[st] for st in required if st in positions]
            if any(vals[i] > vals[i + 1] for i in range(len(vals) - 1)):
                chain = " → ".join(STAGE_RU[st] for st in required)
                add(pid, "Нарушен порядок обязательных этапов",
                    f"Порядок accept-этапов не соответствует цепочке: {chain}")

            if legal_exists and req_type and req_type != "contract":
                sub_legal = accepts[accepts["_stage"] == "legal"]
                if not sub_legal.empty:
                    add(pid, "Лишний юридический этап для не-договорной заявки",
                        f"Тип заявки {req_type}, но есть accept юридического этапа")

        returns_count = len(returns)
        for st in ["check", "manager", "budget", "legal", "execution"]:
            if st == "legal" and not legal_exists:
                continue
            sub = accepts[accepts["_stage"] == st]
            cnt = len(sub)
            if cnt <= 1:
                continue
            if st in ("budget", "legal", "execution") and returns_count == 0:
                add(pid, "Повторный проход этапа без возврата",
                    f"Этап «{STAGE_RU[st]}» выполнен {cnt} раз при отсутствии возвратов")
            elif cnt > returns_count + 1:
                add(pid, "Повторный проход этапа без достаточного числа возвратов",
                    f"Этап «{STAGE_RU[st]}» выполнен {cnt} раз, возвратов: {returns_count}")

    out = pd.DataFrame(
        anomalies,
        columns=["ProcessInstanceId", "AnomalyType", "Explanation"]
    ).drop_duplicates()

    out = out.sort_values(["ProcessInstanceId", "AnomalyType", "Explanation"])
    out.to_csv(
        OUT,
        index=False,
        encoding="utf-8-sig",
        quoting=csv.QUOTE_MINIMAL
    )

    print("Готово.")
    print("Строк аномалий:", len(out))
    print("Файл:", OUT)
    print("Процессов с участием auditor (для ручной проверки):", len(auditor_processes))
    if not out.empty:
        print()
        print("Типы аномалий:")
        print(out["AnomalyType"].value_counts().to_string())


if __name__ == "__main__":
    main()