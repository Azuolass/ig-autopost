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
