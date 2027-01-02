import pytest
from pydantic import ValidationError
from app.drum_events import DrumEvent
from app.main import EventCommitChange

def test_articulation_optional_old_projects_read():
    e = DrumEvent.model_validate({"time_seconds": 0, "instrument": "snare"})
    assert e.articulation is None
    e2 = DrumEvent(time_seconds=0, instrument="crash", articulation="choke")
    assert e2.articulation == "choke"

def test_articulation_invalid_rejected():
    with pytest.raises(ValidationError):
        DrumEvent(time_seconds=0, instrument="snare", articulation="bogus")
    with pytest.raises(ValidationError):
        EventCommitChange(event_id="x", articulation="bogus")

def test_commit_clear_articulation():
    c = EventCommitChange(event_id="x", clear_articulation=True)
    assert c.clear_articulation
