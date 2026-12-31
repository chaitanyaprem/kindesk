"""Frontend copy and disabled states required by the backup review fixes."""
from __future__ import annotations

from pathlib import Path

COMPONENTS = Path(__file__).resolve().parents[1] / "frontend" / "src" / "components"


def test_backup_key_step_offers_only_import_when_destinations_exist() -> None:
    text = (COMPONENTS / "BackupKeyStep.tsx").read_text(encoding="utf-8")
    assert "hasDestinations" in text
    assert "importOnly" in text
    assert "A backup place is already set up" in text
    assert "Your saved recovery key" in text or "saved recovery key" in text
    assert "{!importOnly && (" in text


def test_backup_destination_card_disables_actions_during_restore() -> None:
    text = (COMPONENTS / "BackupDestinationCard.tsx").read_text(encoding="utf-8")
    assert "restoreBlocks" in text
    assert "restore.state === 'preparing'" in text
    assert "restore.state === 'restarting'" in text
    assert text.count("busy !== null || anyRunning || restoreBlocks") >= 2


def test_backups_view_passes_has_destinations_to_key_step() -> None:
    text = (COMPONENTS / "BackupsView.tsx").read_text(encoding="utf-8")
    assert "hasDestinations={status.destinations.length > 0}" in text
