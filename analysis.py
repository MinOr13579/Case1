# -*- coding: utf-8 -*-
import pandas as pd
import io
import sys
import os
import math
FILE = "students.csv"
SLA_MIN = {
    "Проверка заявки": 60,
    "Согласование руководителем": 240,
    "Согласование бюджета": 240,
    "Исполнение заявки": 480,
    "Доработка заявки": 480,
}

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

fh = open(FILE, encoding="utf-8-sig")
raw = fh.read()
fh.close()
lines = raw.strip().split("\n")
header = lines[0]
ncols = header.count(",") + 1
valid = [header]
dropped = 0
for ln in lines[1:]:
    if not ln.strip():
        continue
    if ln.count(",") == ncols - 1:
        valid.append(ln)
    else:
        dropped += 1

df = pd.read_csv(io.StringIO("\n".join(valid)))
df["Timestamp"] = pd.to_datetime(df["Timestamp"])
df = df.sort_values(["ProcessInstanceId", "Timestamp"])
if dropped:
    print("# отброшено строк с битым числом полей:", dropped, "(файл обрезан при выгрузке)")
    print()

amt = df.groupby("ProcessInstanceId")["Amount"].first()
typ = df.groupby("ProcessInstanceId")["RequestType"].first()
t_start = df[df["EventType"] == "process_started"].set_index("ProcessInstanceId")["Timestamp"]
t_end = df[df["EventType"] == "process_completed"].set_index("ProcessInstanceId")["Timestamp"]
dur_h = (t_end - t_start).dt.total_seconds() / 3600
dur_h.dropna(inplace=True)
fin = df[df["EventType"] == "process_completed"].set_index("ProcessInstanceId")["Result"]
print("1. СВОДКА ПО ЖУРНАЛУ")
print("-" * 55)
procs = df["ProcessInstanceId"].unique()
print("всего заявок в выгрузке:", len(procs))
print("строк событий:", len(df))
print("период:", df["Timestamp"].min().strftime("%d.%m %H:%M"), "-", df["Timestamp"].max().strftime("%d.%m %H:%M"))
print()
print("по типам заявок:")
print(typ.value_counts().to_string())
print()
print("по суммам:")
print("  до 10т:    ", (amt < 10000).sum())
print("  10-50т:    ", ((amt >= 10000) & (amt < 50000)).sum())
print("  50-150т:   ", ((amt >= 50000) & (amt < 150000)).sum())
print("  больше 150т:", (amt >= 150000).sum())
print()
print("2. ИТОГИ ОБРАБОТКИ")
print("-" * 55)
print("завершено:", len(fin), "из", len(procs))
print("  fulfilled:", (fin == "fulfilled").sum())
print("  rejected: ", (fin == "rejected").sum())
print("в работе на конец выгрузки:", len(set(procs) - set(fin.index)))
print()
print("отклонённые заявки:")
for pid in fin[fin == "rejected"].index:
    print("  %s | %-8s | %8.2f руб" % (pid[:8], typ[pid], amt[pid]))
print()
print("3. ДЛИТЕЛЬНОСТЬ ПО ТИПАМ ЗАЯВОК")
print("-" * 55)
for t in ["urgent", "standard", "contract"]:
    ids = typ[typ == t].index
    sub = dur_h[dur_h.index.isin(ids)]
    if len(sub) == 0:
        continue
    print("%-9s n=%d  ср %5.2f ч  мед %5.2f ч  макс %5.2f ч" % (
        t, len(sub), sub.mean(), sub.median(), sub.max()))
print()
print("4. ЭТАПЫ И НАРУШЕНИЯ SLA")
print("-" * 55)
tasks = df[df["EventType"].isin(["task_created", "task_completed"])].dropna(subset=["TaskId"])
start_at = {}
for _, r in tasks[tasks["EventType"] == "task_created"].iterrows():
    start_at[r["TaskId"]] = (r["ActivityName"], r["Timestamp"], r["ProcessInstanceId"])

per_act = {}
sla_breach = {}
returns_list = []
rejects_list = []
passes = {}
for _, r in tasks[tasks["EventType"] == "task_completed"].iterrows():
    tid = r["TaskId"]
    if tid not in start_at:
        continue
    act, t0, pid = start_at[tid]
    mins = (r["Timestamp"] - t0).total_seconds() / 60
    per_act.setdefault(act, []).append(mins)

    lim = SLA_MIN.get(act)
    if lim is not None and mins > lim:
        sla_breach[act] = sla_breach.get(act, 0) + 1

    if r["Result"] == "return":
        returns_list.append((pid, act, r["Timestamp"], mins))
    elif r["Result"] == "reject":
        rejects_list.append((pid, act, r["Timestamp"], mins))

    k = (pid, act)
    passes[k] = passes.get(k, 0) + 1
print("%-30s %4s %7s %7s %7s %7s" % ("этап", "n", "ср", "мед", "макс", "SLA>"))
for act, arr in per_act.items():
    arr_sort = sorted(arr)
    med = arr_sort[len(arr_sort) // 2]
    print("%-30s %4d %7.1f %7.1f %7.1f %7d" % (
        act, len(arr), sum(arr) / len(arr), med, max(arr), sla_breach.get(act, 0)))
print()
print("5. ВОЗВРАТЫ")
print("-" * 55)
print("всего возвратов:", len(returns_list))
for pid, act, ts, mins in returns_list:
    print("  %s | %-30s | %5.0f мин | %s" % (pid[:8], act, mins, ts))
print()

print("6. ОТКАЗЫ")
print("-" * 55)
print("всего отказов:", len(rejects_list))
for pid, act, ts, mins in rejects_list:
    print("  %s | %-30s | %5.0f мин | %8.2f руб" % (pid[:8], act, mins, amt[pid]))
print()
print("7. ПОВТОРНЫЕ ПРОХОДЫ (признак доработки)")
print("-" * 55)
found = 0
for (pid, act), cnt in passes.items():
    if cnt > 1:
        print("  %s | %-30s | %d раза" % (pid[:8], act, cnt))
        found += 1
if not found:
    print("  не обнаружено")
print()
print("8. КТО СКОЛЬКО ЗАКРЫЛ")
print("-" * 55)
tc = df[df["EventType"] == "task_completed"]
for role in sorted(tc["Role"].dropna().unique()):
    sub = tc[tc["Role"] == role]
    print("  %-14s задач %3d / людей %d" % (role, len(sub), sub["UserId"].nunique()))
print()
print("9. МЕНЕДЖЕРЫ: КТО ОТКЛОНЯЕТ")
print("-" * 55)
mgr = tc[tc["Role"] == "manager"]
by_user = {}
for _, r in mgr.iterrows():
    if r["Result"] not in ("accept", "reject", "return"):
        continue
    uid = r["UserId"]
    if uid not in by_user:
        by_user[uid] = {"accept": 0, "reject": 0, "return": 0}
    by_user[uid][r["Result"]] += 1

for uid, stats in by_user.items():
    total = sum(stats.values())
    print("  %s  всего %2d | accept %2d | reject %d | return %d" % (
        str(uid)[:8], total, stats["accept"], stats["reject"], stats["return"]))
print()
print("10. ВЫСОКОСУМНЫЕ ЗАЯВКИ (>50т)")
print("-" * 55)
big = amt[amt >= 50000]
for pid in big.index:
    ok = fin.get(pid, "в работе")
    h = dur_h.get(pid)
    if h is not None:
        print("  %s | %8.2f руб | %-10s | %6.1f ч | %s" % (
            pid[:8], big[pid], ok, h, typ[pid]))
    else:
        print("  %s | %8.2f руб | %-10s | %s" % (pid[:8], big[pid], ok, typ[pid]))
print()

print("# готово")