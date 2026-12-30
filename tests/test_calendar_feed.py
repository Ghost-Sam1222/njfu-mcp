"""Exercise NjfuClient, tool dispatch and the JWXT parsers without a campus session."""

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from examples.calendar_feed import refresh
from njfu_mcp import NjfuClient


def calendar(label="2030-2031学年第一学期"):
    rows = []
    # The second teaching week does not immediately follow the first.
    for week, first in [(1, 2), (2, 16)]:
        cells = "".join(f'<td title="2030年09月{day:02d}"></td>' for day in range(first, first + 7))
        rows.append(f"<tr><td>{week}</td>{cells}</tr>")
    return f'<option selected>{label}</option><table id="kbtable">{"".join(rows)}</table>'


SCHEDULE = (
    '<table id="timetable"><tr><th>星期一</th></tr><tr><th>01-02</th>'
    '<td><div class="kbcontent">示例课<br><font title="教师">示例教师</font>'
    '<br><font title="周次(节次)">1，2(周)[01-02-03节]</font>'
    '<br><font title="教室">A101</font></div></td>' + "<td></td>" * 6 + "</tr></table>"
)
BATCHES = '[{"kw0401id":"test","ksmc":"模拟批次"}]'


def exam(time):
    fields = "序号 校区 考试校区 考试场次 课程编号 课程名称 授课教师 考试时间 考场 座位号 准考证号 备注 操作"
    headers = "".join(f"<th>{field}</th>" for field in fields.split())
    cells = ["1", "甲", "乙", "1", "C1", "示例课", "示例教师", time, "B102", "seat", "private-id", "", ""]
    row = "".join(f"<td>{value}</td>" for value in cells)
    return f'<table id="dataList"><tr>{headers}</tr><tr>{row}</tr></table>'


class CalendarFeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "feeds"
        self.client = NjfuClient(config_dir=Path(tmp.name) / "session")
        auth = patch.object(self.client.service.auth, "run_authenticated", side_effect=lambda **kw: kw["action"](None))
        auth.start()
        self.addCleanup(auth.stop)
        request = patch.object(self.client.service.jwxt, "_raw_request")
        self.request = request.start()
        self.addCleanup(request.stop)

    def test_selected_semester_and_exact_period(self):
        self.request.side_effect = [calendar(), SCHEDULE]
        refresh(self.client, "courses", self.folder)
        self.assertEqual(self.request.call_args.kwargs["form_data"]["xnxq01id"], "2030-2031-1")
        data = (self.folder / "courses.ics").read_bytes()
        self.assertEqual(data.count(b"BEGIN:VEVENT"), 2)
        self.assertIn(b"DTSTART:20300902T000000Z", data)
        self.assertIn(b"DTEND:20300916T024500Z", data)
        self.assertNotIn(b"20300909T", data)
        self.assertNotIn("示例教师".encode(), data)

    def test_exam_batch_and_private_columns(self):
        self.request.side_effect = [calendar("2030-2031 秋季学期"), BATCHES, exam("2031年01月04日 10:15:00～12:15:00")]
        refresh(self.client, "exams", self.folder)
        self.assertEqual(self.request.call_args.kwargs["form_data"]["xnxqid"], "2030-2031-1")
        data = (self.folder / "exams.ics").read_bytes()
        self.assertIn(b"DTSTART:20310104T021500Z", data)
        self.assertIn(b"DTEND:20310104T041500Z", data)
        self.assertNotIn(b"LOCATION:", data)
        self.assertNotIn(b"private-id", data)
        self.assertNotIn(b"seat", data)

    def test_makeup_and_odd_weeks(self):
        self.request.side_effect = [calendar("2030-2031-1"), SCHEDULE.replace("1，2(周)", "1-2(单周)")]
        day = date(2030, 9, 2)
        refresh(self.client, "courses", self.folder, closed={day}, makeup={date(2030, 9, 7): day})
        data = (self.folder / "courses.ics").read_bytes()
        self.assertEqual(data.count(b"BEGIN:VEVENT"), 1)
        self.assertIn(b"DTSTART:20300907T000000Z", data)

    def test_invalid_courses_and_failed_write_keep_file(self):
        path = self.folder / "courses.ics"
        self.request.side_effect = [calendar(), SCHEDULE]
        refresh(self.client, "courses", self.folder)
        before = path.read_bytes()
        for responses in ([calendar("未知学期")], [calendar(), SCHEDULE.replace("03节", "13节")],
                          [calendar(), SCHEDULE.replace("1，2", "1，3")], [calendar("2035-2036-1"), SCHEDULE]):
            self.request.side_effect = responses
            with self.assertRaises(ValueError):
                refresh(self.client, "courses", self.folder)
        self.request.side_effect = [calendar(), SCHEDULE]
        with patch("examples.calendar_feed.os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            refresh(self.client, "courses", self.folder)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.folder.iterdir()), [path])

    def test_exam_failures_preserve_file(self):
        self.folder.mkdir()
        path = self.folder / "exams.ics"
        path.write_bytes(b"old")
        valid = exam("2030-12-01 9:00-11:00")
        batches = json.dumps([{"kw0401id": str(i)} for i in range(13)])
        for responses in (["[]"], [BATCHES, exam("待定")], [BATCHES, valid.replace("<td>B102</td>", "")],
                          [batches] + [valid] * 12):
            self.request.side_effect = [calendar(), *responses]
            with patch("njfu_mcp.adapters.jwxt.time.sleep"), self.assertRaises(ValueError):
                refresh(self.client, "exams", self.folder)
            self.assertEqual(path.read_bytes(), b"old")

    def test_uid_survives_room_change_and_utf8_folding(self):
        uids = []
        for room in ("A101", "B102"):
            schedule = SCHEDULE.replace("A101", room).replace("示例课", "超长课名" * 10 + ",;")
            self.request.side_effect = [calendar(), schedule]
            refresh(self.client, "courses", self.folder)
            lines = (self.folder / "courses.ics").read_bytes().split(b"\r\n")
            self.assertTrue(all(len(line) <= 75 for line in lines))
            self.assertIn(b"LOCATION:" + room.encode(), lines)
            self.assertIn(r"\,\;", "".join(line.decode() for line in lines))
            uids.append([line for line in lines if line.startswith(b"UID:")])
        self.assertEqual(uids[0], uids[1])

    def test_fullwidth_period_and_week_separator(self):
        schedule = SCHEDULE.replace("1，2(周)[01-02-03节]", "1；2(周)［01-02-03节］")
        self.request.side_effect = [calendar(), schedule]
        refresh(self.client, "courses", self.folder)
        data = (self.folder / "courses.ics").read_bytes()
        self.assertEqual(data.count(b"BEGIN:VEVENT"), 2)
        self.assertIn(b"DTEND:20300916T024500Z", data)

    def test_equal_column_count_does_not_expose_seat_as_room(self):
        shifted = exam("2031-01-04 10:15~12:15").replace("<td>B102</td>", "")
        shifted = shifted.replace("</td></tr>", "</td><td></td></tr>")
        self.request.side_effect = [calendar(), BATCHES, shifted]
        refresh(self.client, "exams", self.folder)
        data = (self.folder / "exams.ics").read_bytes()
        self.assertNotIn(b"seat", data)
        self.assertNotIn(b"LOCATION:", data)
