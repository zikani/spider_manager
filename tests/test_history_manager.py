"""
Tests for HistoryManager
"""

import os
import tempfile
from datetime import datetime, timedelta

import pytest
import pytest_asyncio

from core.history_manager import HistoryEntry, HistoryFilter, HistoryManager


@pytest.fixture
def temp_db():
    """Create a temporary database for testing."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".db", delete=False) as f:
        db_path = f.name
    yield db_path
    if os.path.exists(db_path):
        os.unlink(db_path)


@pytest_asyncio.fixture
async def history_manager(temp_db):
    """Create a HistoryManager instance with temporary database."""
    manager = HistoryManager(db_path=temp_db)
    yield manager
    await manager.close()


def _make_entry(
    entry_id: str = "test-id-1",
    state: str = "completed",
    downloaded: int = 1024 * 1024,
    total_size: int = 1024 * 1024,
    created_at: float | None = None,
    started_at: float | None = None,
    completed_at: float | None = None,
) -> HistoryEntry:
    now = datetime.now().timestamp()
    return HistoryEntry(
        id=entry_id,
        url="https://example.com/file.zip",
        filename="file.zip",
        save_path="/Downloads",
        total_size=total_size,
        downloaded=downloaded,
        state=state,
        category="Compressed",
        download_mode="direct",
        speed=1024 * 1024,
        peak_speed=2 * 1024 * 1024,
        eta=0,
        error="",
        retry_count=0,
        created_at=created_at if created_at is not None else now,
        started_at=started_at if started_at is not None else now,
        completed_at=completed_at if completed_at is not None else now,
        tags=["test", "sample"],
        referrer="https://example.com",
        headers={"User-Agent": "test"},
    )


@pytest.fixture
def sample_entry():
    """Create a sample history entry."""
    return _make_entry()


class TestHistoryManager:
    """Test cases for HistoryManager."""

    @pytest.mark.asyncio
    async def test_add_entry(self, history_manager, sample_entry):
        """Test adding a history entry."""
        await history_manager.add_entry(sample_entry)
        retrieved = await history_manager.get_entry(sample_entry.id)
        assert retrieved is not None
        assert retrieved.id == sample_entry.id
        assert retrieved.filename == sample_entry.filename

    @pytest.mark.asyncio
    async def test_update_entry(self, history_manager, sample_entry):
        """Test updating a history entry."""
        await history_manager.add_entry(sample_entry)
        sample_entry.downloaded = 512 * 1024
        await history_manager.update_entry(sample_entry)
        retrieved = await history_manager.get_entry(sample_entry.id)
        assert retrieved is not None
        assert retrieved.downloaded == 512 * 1024

    @pytest.mark.asyncio
    async def test_get_all_entries(self, history_manager, sample_entry):
        """Test getting all entries."""
        await history_manager.add_entry(sample_entry)
        entries = await history_manager.get_all_entries()
        assert len(entries) == 1
        assert entries[0].id == sample_entry.id

    @pytest.mark.asyncio
    async def test_filter_by_completed(self, history_manager, sample_entry):
        """Test filtering by completed state."""
        await history_manager.add_entry(sample_entry)
        entries = await history_manager.get_all_entries(filter_type=HistoryFilter.COMPLETED)
        assert len(entries) == 1
        assert entries[0].is_completed

    @pytest.mark.asyncio
    async def test_filter_by_failed(self, history_manager, sample_entry):
        """Test filtering by failed state."""
        sample_entry.state = "error"
        await history_manager.add_entry(sample_entry)
        entries = await history_manager.get_all_entries(filter_type=HistoryFilter.FAILED)
        assert len(entries) == 1
        assert entries[0].is_failed

    @pytest.mark.asyncio
    async def test_search(self, history_manager, sample_entry):
        """Test search functionality."""
        await history_manager.add_entry(sample_entry)
        results = await history_manager.search("file.zip")
        assert len(results) == 1
        assert results[0].filename == "file.zip"

    @pytest.mark.asyncio
    async def test_get_categories(self, history_manager, sample_entry):
        """Test getting unique categories."""
        await history_manager.add_entry(sample_entry)
        categories = await history_manager.get_categories()
        assert "Compressed" in categories

    @pytest.mark.asyncio
    async def test_get_stats(self, history_manager, sample_entry):
        """Test getting statistics."""
        await history_manager.add_entry(sample_entry)
        stats = await history_manager.get_stats()
        assert stats["total_entries"] == 1
        assert stats["completed"] == 1
        assert stats["success_rate"] == 100.0

    @pytest.mark.asyncio
    async def test_delete_entry(self, history_manager, sample_entry):
        """Test deleting an entry."""
        await history_manager.add_entry(sample_entry)
        deleted = await history_manager.delete_entry(sample_entry.id)
        assert deleted is True
        retrieved = await history_manager.get_entry(sample_entry.id)
        assert retrieved is None

    @pytest.mark.asyncio
    async def test_clear_all(self, history_manager, sample_entry):
        """Test clearing all entries."""
        await history_manager.add_entry(sample_entry)
        count = await history_manager.clear_all()
        assert count == 1
        entries = await history_manager.get_all_entries()
        assert len(entries) == 0

    @pytest.mark.asyncio
    async def test_clear_old_entries(self, history_manager):
        """Test clearing old entries."""
        old_entry = _make_entry(
            entry_id="old-id",
            created_at=(datetime.now() - timedelta(days=35)).timestamp(),
        )
        await history_manager.add_entry(old_entry)

        recent_entry = _make_entry(
            entry_id="recent-id",
            created_at=datetime.now().timestamp(),
        )
        await history_manager.add_entry(recent_entry)

        count = await history_manager.clear_old_entries(30)
        assert count == 1

        entries = await history_manager.get_all_entries()
        assert len(entries) == 1
        assert entries[0].id == "recent-id"

    @pytest.mark.asyncio
    async def test_export_to_csv(self, history_manager, sample_entry, temp_db):
        """Test exporting to CSV."""
        await history_manager.add_entry(sample_entry)
        csv_path = temp_db.replace(".db", ".csv")
        history_manager.export_to_csv(csv_path)
        assert os.path.exists(csv_path)
        with open(csv_path, encoding="utf-8") as f:
            content = f.read()
        assert "file.zip" in content
        os.unlink(csv_path)

    @pytest.mark.asyncio
    async def test_export_to_json(self, history_manager, sample_entry, temp_db):
        """Test exporting to JSON."""
        await history_manager.add_entry(sample_entry)
        json_path = temp_db.replace(".db", ".json")
        history_manager.export_to_json(json_path)
        assert os.path.exists(json_path)
        with open(json_path, encoding="utf-8") as f:
            content = f.read()
        assert "file.zip" in content
        os.unlink(json_path)


class TestHistoryEntry:
    """Test cases for HistoryEntry."""

    def test_progress_calculation(self):
        """Test progress calculation."""
        entry = _make_entry(
            entry_id="test",
            state="downloading",
            total_size=1024 * 1024,
            downloaded=512 * 1024,
        )
        assert entry.progress == 50.0

    def test_duration_calculation(self):
        """Test duration calculation."""
        now = datetime.now()
        entry = _make_entry(
            entry_id="test",
            state="completed",
            started_at=now.timestamp(),
            completed_at=(now + timedelta(seconds=10)).timestamp(),
        )
        assert entry.duration == 10.0

    def test_size_str(self):
        """Test size string formatting."""
        entry = _make_entry(
            entry_id="test",
            state="queued",
            total_size=1024 * 1024,
            downloaded=0,
        )
        assert "MB" in entry.size_str or "MiB" in entry.size_str
