from datetime import date, datetime
from autopost.drive_queue import reserve, TZ

now = datetime(2026,12,17,19,10,tzinfo=TZ)
day = date(2026,12,17)

def test_shift():
    items = [dict(date="2026-12-18",slot=3,at="2026-12-18 19:00")]
    for d in range(17,20):
        for slot in (1,2):
            dt = day.replace(day=d)
            row = reserve(items,{},dt,slot,now)
            assert row["at"] == f"2026-12-{d+1} {13+2*slot}:00"
            items.append(row)
            assert reserve(items,{},dt,slot,now) is None
    assert reserve(items,{},day.replace(day=19),3,now)["at"]=="2026-12-19 19:00"

def test_guards():
    assert not reserve([],{"2026-12-17#1":{}},day,1,now)
    assert not reserve([dict(date=str(day),slot=1,skip=True)],{},day,1,now)
    assert reserve([],{},day,1,now.replace(hour=14,minute=45))["at"]=="2026-12-18 15:00"

def test_moved_folder(monkeypatch):
    from autopost import publish, drive
    import pytest
    visited = []
    class Fake:
        def list_children(self, fid):
            visited.append(fid)
            return []
    monkeypatch.setattr(drive, 'Drive', Fake)
    monkeypatch.setattr(publish.music, 'load_json', lambda *_: [dict(date=str(day),slot=1,folder_id='stable',folder_name='01_Test')])
    with pytest.raises(RuntimeError, match='at least 2'):
        publish.fetch_post(day, 1)
    assert visited == ['stable']


def test_scan_numbering(monkeypatch, tmp_path):
    import json
    from autopost import drive_queue as dq, drive

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 19, 13, tzinfo=tz)

    folder = drive.DriveFile("post", "03_Athlete_Carousel", drive.FOLDER_MIME)
    files = []
    queue = tmp_path / "queue.json"
    state = tmp_path / "published.json"
    state.write_text("{}")
    monkeypatch.setattr(dq, "datetime", Clock)
    monkeypatch.setattr(dq, "QUEUE", queue)
    monkeypatch.setattr(dq.publish, "STATE_FILE", state)
    monkeypatch.setattr(drive, "Drive", lambda: type("Fake", (), {"list_children": lambda self, fid: files})())
    monkeypatch.setattr(drive, "root_folder_id", lambda: "root")
    monkeypatch.setattr(drive, "day_posts", lambda _, root, d: (None, [folder] if d == date(2026,12,19) else [], []))
    monkeypatch.setattr(dq, "validate", lambda d, slot: None)
    for numbers, valid in [([6,0,1,3,4,5], True), ([2,1], True), ([0,0,1], False), ([2,3], False)]:
        queue.write_text("[]")
        files[:] = [drive.DriveFile(str(i), f"{n:02}_photo.jpg", "image/jpeg", "2026-12-18T18:00:00Z")
                    for i,n in enumerate(numbers)]
        assert dq.main() == int(not valid)
        rows = json.loads(queue.read_text())
        assert len(rows) == int(valid)
        if valid:
            assert rows[0]["at"] == "2026-12-19 19:00"
            assert dq.main() == 0
            assert json.loads(queue.read_text()) == rows
