import pytest
from fastapi.testclient import TestClient
from app import main

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(main, "UPLOAD_DIR", tmp_path / "data" / "uploads")
    monkeypatch.setattr(main, "ANALYSIS_DIR", tmp_path / "data" / "analysis")
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "data" / "test.sqlite3")
    with TestClient(main.app) as c:
        yield c

def test_job_progress_fields_and_diagnostics(client):
    r = client.post("/api/projects", files={"audio": ("x.wav", b"audio", "audio/wav")})
    pid = r.json()["id"]
    job = client.post(f"/api/projects/{pid}/analyze")
    assert job.json()["stage"] == "queued" and job.json()["progress"] == 0
    got = client.get(f"/api/analysis-jobs/{job.json()['job_id']}").json()
    assert "stage" in got and "progress" in got
    diag = client.get("/api/diagnostics/export")
    assert diag.status_code == 200
    assert "diagnostic" in diag.text and "x.wav" not in diag.text
    assert "attachment" in diag.headers["content-disposition"]
