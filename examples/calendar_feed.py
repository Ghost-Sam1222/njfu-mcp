"""从当前学期的教学周历、课表和考试批次生成私有日历。仅写本地文件，不对外监听。"""

import argparse
import hashlib
import os
import re
import tempfile
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from njfu_mcp import NjfuClient
from njfu_mcp.adapters.jwxt import parse_exact_period, parse_weeks

CHINA = timezone(timedelta(hours=8))
# 示例作息，使用前按校区调整。
START = "08:00 08:55 10:00 10:55 14:00 14:50 15:55 16:45 18:30 19:20 20:15 21:05".split()


def semester_id(label):
    # calendar() returns the selected option's display text; queries need the ID.
    text = re.sub(r"\s+", "", label)
    text = re.sub(r"(?:学年)?(秋季|春季)学期$", lambda m: "-1" if m[1] == "秋季" else "-2", text)
    match = re.fullmatch(r"(\d{4})-(\d{4})(?:-|学年第?)([123一二三])(?:学期)?", text)
    if not match or int(match[2]) != int(match[1]) + 1:
        raise ValueError("无法识别学期")
    number = match[3].translate(str.maketrans("一二三", "123"))
    return f"{match[1]}-{match[2]}-{number}"


def courses(client, term, calendar, closed, makeup):
    weeks = {}
    for week in calendar["weeks"]:
        first = date.fromisoformat(week["startDate"])
        last = date.fromisoformat(week["endDate"])
        if (week["week"] != len(weeks) + 1 or not 0 <= (last - first).days <= 6
                or first.year < int(term[:4]) or last.year > int(term[5:9])
                or (weeks and first <= weeks[len(weeks)][1])):
            raise ValueError("教学周历不完整")
        weeks[week["week"]] = (first, last)

    for row in client.schedule(semester=term, fmt="json")["courses"]:
        weekday = row["weekday"]
        # Full-width punctuation can make the SDK fall back to the grid row
        # or match only the final week. Check the complete expression first.
        raw = row["weekRaw"]
        normalized = unicodedata.normalize("NFKC", raw).replace("、", ",").replace(";", ",")
        spec = re.sub(r"\s+", "", normalized)
        if not re.fullmatch(r"(?:\d+(?:[,-]\d+)*\([单双]?周\),?)+(?:\[\d+(?:-\d+)*节\])?", spec):
            raise ValueError("无法识别周次节次")
        for part in re.findall(r"[\d,-]+(?=\()", spec):
            for span in part.strip(",").split(","):
                bounds = list(map(int, span.split("-")))
                if len(bounds) > 2 or not 1 <= bounds[0] <= bounds[-1] <= len(weeks):
                    raise ValueError("周次超出教学周历")
        numbers = parse_weeks(spec) if spec != raw else row["classWeek"]
        period = parse_exact_period(spec) or row["classPeriod"]
        first, last = map(int, period.split("-"))
        if not (1 <= first <= last <= len(START) and 1 <= weekday <= 7 and numbers):
            raise ValueError("课表信息不完整")
        for number in numbers:
            start, stop = weeks[number]
            day = start + timedelta(days=(weekday - start.isoweekday()) % 7)
            if day > stop:
                raise ValueError("周历不完整")
            # Copy original lessons before applying closures. Never move exams.
            dates = {actual for actual, source in makeup.items() if source == day}
            if day not in closed:
                dates.add(day)
            for actual in sorted(dates):
                begin = datetime.fromisoformat(f"{actual}T{START[first - 1]}")
                end = datetime.fromisoformat(f"{actual}T{START[last - 1]}") + timedelta(minutes=45)
                yield row["courseName"], begin, end, row["classroom"]


def exams(client, term):
    data = client.exams(semester=term, kind="schedule")
    if not 1 <= data["sessionCount"] <= 12:  # SDK 至多读取前 12 批
        raise ValueError("无考试批次或批次未读全")
    columns = set(data["columns"])
    clock = r"(\d{1,2}:\d{2}(?::\d{2})?)"
    for row in data["items"]:
        # Reject shifted rows. Even matching counts cannot guarantee a safe room column.
        if len(columns) != len(data["columns"]) or set(row) != columns | {"考试批次"}:
            raise ValueError("考试表格列数不匹配")
        text = unicodedata.normalize("NFKC", row.get("考试日期", "") + " " + row["考试时间"])
        day = re.search(r"(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})", text)
        times = re.search(rf"(?<![\d:]){clock}\s*[-~至到—]\s*{clock}(?![\d:])", text)
        if not day or not times or not int(term[:4]) <= int(day[1]) <= int(term[5:9]):
            raise ValueError("缺少考试日期或起止时间")
        when = date(*map(int, day.groups()))
        begin, end = [datetime.combine(when, time(*map(int, t.split(":")))) for t in times.groups()]
        title = row.get("课程名称") or row.get("考试科目", "")
        yield title, begin, end, ""


def escape(text):
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    return re.sub(r"([\\;,])", r"\\\1", text)


def fold(line):
    part = bytearray()
    for char in line:
        raw = char.encode()
        if len(part) + len(raw) > 75:
            yield bytes(part)
            part = bytearray(b" ")
        part.extend(raw)
    yield bytes(part)


def utc(value):
    return value.replace(tzinfo=CHINA).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def refresh(client, kind, directory, *, closed=(), makeup=None):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//NJFU MCP//Calendar//CN"]
    seen = {}
    if kind not in ("courses", "exams"):
        raise ValueError("未知日历")
    calendar = client.calendar()
    term = semester_id(calendar["semester"])
    if kind == "courses":
        events = courses(client, term, calendar, closed, makeup or {})
    else:
        events = exams(client, term)
    for title, begin, end, room in events:
        if not title.strip() or end <= begin:
            raise ValueError("无效日程")
        uid = hashlib.sha256(f"{term}/{kind}/{begin}/{title}".encode()).hexdigest()
        if uid in seen:
            if seen[uid] != (end, room):
                raise ValueError("日程冲突")
            continue
        seen[uid] = (end, room)
        lines.extend(["BEGIN:VEVENT", f"UID:{uid}@njfu-mcp.invalid", f"DTSTAMP:{stamp}",
                      f"DTSTART:{utc(begin)}", f"DTEND:{utc(end)}",
                      "SUMMARY:" + escape(title)])
        if room:
            lines.append("LOCATION:" + escape(room))
        lines.append("END:VEVENT")
    if not seen:
        raise ValueError("暂时没有日程")
    lines.append("END:VCALENDAR")
    payload = b"".join(chunk + b"\r\n" for line in lines for chunk in fold(line))
    directory = directory.expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        path = Path(tmp.name)
        try:
            tmp.write(payload)
            tmp.close()
            os.replace(path, directory / (kind + ".ics"))
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["courses", "exams"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        refresh(NjfuClient(), args.kind, args.directory)
    except Exception:
        parser.exit(1, "未更新，请检查登录状态、学期、日程完整性及目录权限。\n")
