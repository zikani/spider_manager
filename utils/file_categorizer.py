"""
File Categorizer - Automatically categorize files by type for organized downloads.
Enhanced with custom rules, import/export, and priority-based categorization.
"""

import os
import json
from pathlib import Path
from typing import Optional, List, Dict, Any
from dataclasses import dataclass, asdict
from enum import Enum

from utils.logger import get_logger

log = get_logger(__name__)


class FileCategory:
    """File category constants."""

    PROGRAMS = "Programs"
    DOCUMENTS = "Documents"
    COMPRESSED = "Compressed"
    PICTURES = "Pictures"
    VIDEO = "Video"
    AUDIO = "Audio"
    OTHER = "Other"

    @classmethod
    def all_categories(cls) -> List[str]:
        """Get list of all predefined categories."""
        return [
            cls.PROGRAMS,
            cls.DOCUMENTS,
            cls.COMPRESSED,
            cls.PICTURES,
            cls.VIDEO,
            cls.AUDIO,
            cls.OTHER,
        ]


class RuleType(Enum):
    """Types of categorization rules."""

    EXTENSION = "extension"
    MIME_TYPE = "mime_type"
    FILENAME_PATTERN = "filename_pattern"
    URL_PATTERN = "url_pattern"
    SIZE_RANGE = "size_range"


@dataclass
class CategorizationRule:
    """Custom categorization rule."""

    name: str
    rule_type: RuleType
    pattern: str
    category: str
    priority: int = 50  # Higher priority rules are checked first
    enabled: bool = True
    size_min: Optional[int] = None  # For size range rules (bytes)
    size_max: Optional[int] = None  # For size range rules (bytes)

    def matches(
        self,
        filename: str,
        mime_type: Optional[str] = None,
        url: Optional[str] = None,
        size: Optional[int] = None,
    ) -> bool:
        """Check if this rule matches the given criteria."""
        if not self.enabled:
            return False

        import re

        if self.rule_type == RuleType.EXTENSION:
            ext = Path(filename).suffix.lower()
            return ext == self.pattern.lower() or filename.lower().endswith(self.pattern.lower())

        elif self.rule_type == RuleType.MIME_TYPE:
            if mime_type:
                return self.pattern.lower() in mime_type.lower()
            return False

        elif self.rule_type == RuleType.FILENAME_PATTERN:
            try:
                return re.search(self.pattern, filename, re.IGNORECASE) is not None
            except re.error:
                return self.pattern.lower() in filename.lower()

        elif self.rule_type == RuleType.URL_PATTERN:
            if url:
                try:
                    return re.search(self.pattern, url, re.IGNORECASE) is not None
                except re.error:
                    return self.pattern.lower() in url.lower()
            return False

        elif self.rule_type == RuleType.SIZE_RANGE:
            if size is not None:
                if self.size_min is not None and size < self.size_min:
                    return False
                if self.size_max is not None and size > self.size_max:
                    return False
                return True
            return False

        return False


class EnhancedCategorizer:
    """Enhanced file categorizer with custom rules and priority support."""

    CATEGORY_MAP = {
        FileCategory.PROGRAMS: [
            ".exe",
            ".msi",
            ".app",
            ".dmg",
            ".deb",
            ".rpm",
            ".apk",
            ".ipa",
            ".jar",
            ".war",
            ".ear",
            ".sh",
            ".bat",
            ".cmd",
            ".ps1",
            ".vbs",
            ".dll",
            ".so",
            ".dylib",
            ".lib",
            ".a",
            ".o",
            ".bin",
            ".iso",
            ".img",
            ".vhd",
            ".vmdk",
            ".ova",
            ".ovf",
            ".qcow2",
            ".vdi",
        ],
        FileCategory.DOCUMENTS: [
            ".pdf",
            ".doc",
            ".docx",
            ".xls",
            ".xlsx",
            ".ppt",
            ".pptx",
            ".odt",
            ".ods",
            ".odp",
            ".rtf",
            ".txt",
            ".csv",
            ".tex",
            ".epub",
            ".mobi",
            ".azw3",
            ".pages",
            ".numbers",
            ".key",
            ".md",
            ".markdown",
            ".json",
            ".xml",
            ".yaml",
            ".yml",
            ".ini",
        ],
        FileCategory.COMPRESSED: [
            ".zip",
            ".rar",
            ".7z",
            ".tar",
            ".gz",
            ".gzip",
            ".bz2",
            ".xz",
            ".lzma",
            ".cab",
            ".ace",
            ".arj",
            ".lzh",
            ".z",
            ".tgz",
            ".tbz",
            ".txz",
            ".tlz",
            ".apk",
            ".ipa",
            ".deb",
            ".rpm",
            ".dmg",
            ".pkg",
        ],
        FileCategory.PICTURES: [
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".bmp",
            ".tiff",
            ".tif",
            ".webp",
            ".svg",
            ".ico",
            ".psd",
            ".ai",
            ".eps",
            ".raw",
            ".cr2",
            ".nef",
            ".orf",
            ".sr2",
            ".dng",
            ".heic",
            ".heif",
            ".avif",
            ".jxl",
        ],
        FileCategory.VIDEO: [
            ".mp4",
            ".avi",
            ".mkv",
            ".mov",
            ".wmv",
            ".flv",
            ".webm",
            ".m4v",
            ".3gp",
            ".3g2",
            ".mpg",
            ".mpeg",
            ".mpe",
            ".m2v",
            ".ts",
            ".mts",
            ".m2ts",
            ".vob",
            ".ogv",
            ".drc",
            ".rm",
            ".rmvb",
            ".asf",
            ".amv",
            ".mxf",
            ".roq",
            ".nsv",
            ".f4v",
            ".f4p",
            ".f4a",
            ".f4b",
        ],
        FileCategory.AUDIO: [
            ".mp3",
            ".wav",
            ".ogg",
            ".flac",
            ".aac",
            ".m4a",
            ".wma",
            ".opus",
            ".aiff",
            ".au",
            ".ra",
            ".mka",
            ".ac3",
            ".dts",
            ".ape",
            ".wv",
            ".tta",
            ".alac",
            ".amr",
            ".3ga",
            ".mid",
            ".midi",
            ".gsm",
        ],
    }

    def __init__(self, rules_file: Optional[str] = None):
        """
        Initialize EnhancedCategorizer.

        Args:
            rules_file: Path to custom rules JSON file. If None, uses default location.
        """
        self.custom_rules: List[CategorizationRule] = []
        self.rules_file = rules_file
        if rules_file:
            self.load_rules(rules_file)

    def add_rule(self, rule: CategorizationRule) -> None:
        """Add a custom categorization rule."""
        self.custom_rules.append(rule)
        # Sort by priority (higher first)
        self.custom_rules.sort(key=lambda r: r.priority, reverse=True)
        log.debug("Added categorization rule: %s", rule.name)

    def remove_rule(self, rule_name: str) -> bool:
        """Remove a custom rule by name."""
        for i, rule in enumerate(self.custom_rules):
            if rule.name == rule_name:
                self.custom_rules.pop(i)
                log.debug("Removed categorization rule: %s", rule_name)
                return True
        return False

    def get_rule(self, rule_name: str) -> Optional[CategorizationRule]:
        """Get a custom rule by name."""
        for rule in self.custom_rules:
            if rule.name == rule_name:
                return rule
        return None

    def get_all_rules(self) -> List[CategorizationRule]:
        """Get all custom rules."""
        return self.custom_rules.copy()

    def categorize(
        self,
        filename: str,
        mime_type: Optional[str] = None,
        url: Optional[str] = None,
        size: Optional[int] = None,
    ) -> str:
        """
        Categorize a file using custom rules with priority, then fallback to default.

        Args:
            filename: File name or path
            mime_type: Optional MIME type
            url: Optional URL (for URL pattern rules)
            size: Optional file size in bytes (for size range rules)

        Returns:
            Category string
        """
        # Check custom rules first (sorted by priority)
        for rule in self.custom_rules:
            if rule.matches(filename, mime_type, url, size):
                log.debug(
                    "File '%s' matched custom rule '%s' -> %s", filename, rule.name, rule.category
                )
                return rule.category

        # Fallback to default categorization
        if mime_type:
            category = self.categorize_by_mime(mime_type)
            if category != FileCategory.OTHER:
                return category

        return self.categorize_by_extension(filename)

    @classmethod
    def categorize_by_extension(cls, filename: str) -> str:
        """Categorize file based on its extension."""
        if not filename:
            return FileCategory.OTHER

        ext = Path(filename).suffix.lower()

        for category, extensions in cls.CATEGORY_MAP.items():
            if ext in extensions:
                return category

        return FileCategory.OTHER

    @classmethod
    def categorize_by_mime(cls, mime_type: Optional[str]) -> str:
        """Categorize file based on MIME type."""
        if not mime_type:
            return FileCategory.OTHER

        mime_lower = mime_type.lower()

        if mime_type.startswith("application/"):
            if (
                "zip" in mime_lower
                or "rar" in mime_lower
                or "tar" in mime_lower
                or "compressed" in mime_lower
            ):
                return FileCategory.COMPRESSED
            if "pdf" in mime_lower:
                return FileCategory.DOCUMENTS
            if "executable" in mime_lower or "x-msdownload" in mime_lower or "x-msi" in mime_lower:
                return FileCategory.PROGRAMS
            return FileCategory.OTHER

        if mime_type.startswith("image/"):
            return FileCategory.PICTURES

        if mime_type.startswith("video/"):
            return FileCategory.VIDEO

        if mime_type.startswith("audio/"):
            return FileCategory.AUDIO

        if mime_type.startswith("text/"):
            return FileCategory.DOCUMENTS

        return FileCategory.OTHER

    @classmethod
    def categorize(cls, filename: str, mime_type: Optional[str] = None) -> str:
        """Categorize file using both extension and MIME type."""
        if mime_type:
            category = cls.categorize_by_mime(mime_type)
            if category != FileCategory.OTHER:
                return category

        return cls.categorize_by_extension(filename)

    def save_rules(self, file_path: Optional[str] = None) -> None:
        """
        Save custom rules to JSON file.

        Args:
            file_path: Path to save rules. If None, uses the rules_file from initialization.
        """
        target_path = file_path or self.rules_file
        if not target_path:
            raise ValueError("No file path specified for saving rules")

        rules_data = []
        for rule in self.custom_rules:
            rule_dict = asdict(rule)
            rule_dict["rule_type"] = rule.rule_type.value
            rules_data.append(rule_dict)

        with open(target_path, "w", encoding="utf-8") as f:
            json.dump(rules_data, f, indent=2, ensure_ascii=False)

        log.info("Saved %d categorization rules to %s", len(self.custom_rules), target_path)

    def load_rules(self, file_path: str) -> int:
        """
        Load custom rules from JSON file.

        Args:
            file_path: Path to load rules from

        Returns:
            Number of rules loaded
        """
        with open(file_path, "r", encoding="utf-8") as f:
            rules_data = json.load(f)

        loaded = 0
        for rule_dict in rules_data:
            try:
                rule_dict["rule_type"] = RuleType(rule_dict["rule_type"])
                rule = CategorizationRule(**rule_dict)
                self.add_rule(rule)
                loaded += 1
            except (KeyError, ValueError) as e:
                log.warning("Failed to load rule: %s - %s", rule_dict.get("name", "unknown"), e)

        log.info("Loaded %d categorization rules from %s", loaded, file_path)
        return loaded

    def export_rules(self, file_path: str) -> None:
        """
        Export custom rules to JSON file.

        Args:
            file_path: Path to export rules to
        """
        self.save_rules(file_path)

    def import_rules(self, file_path: str, merge: bool = True) -> int:
        """
        Import custom rules from JSON file.

        Args:
            file_path: Path to import rules from
            merge: If True, merges with existing rules. If False, replaces all rules.

        Returns:
            Number of rules imported
        """
        if not merge:
            self.custom_rules.clear()

        return self.load_rules(file_path)


class DownloadPathManager:
    """Manages download paths with automatic categorization."""

    # Class-level cache for directory existence checks
    _ensured_dirs: set = set()
    _cache_lock = None

    def __init__(self, base_download_dir: str):
        self.base_dir = Path(base_download_dir)
        self.temp_dir = self.base_dir / "Temp"
        self._ensure_directories()

    def _ensure_directories(self):
        """Ensure all category directories exist (cached per session)."""
        # Use session-level cache to avoid repeated checks
        base_key = str(self.base_dir)
        if base_key in DownloadPathManager._ensured_dirs:
            return

        categories = [
            FileCategory.PROGRAMS,
            FileCategory.DOCUMENTS,
            FileCategory.COMPRESSED,
            FileCategory.PICTURES,
            FileCategory.VIDEO,
            FileCategory.AUDIO,
            FileCategory.OTHER,
            "Temp",
        ]

        for category in categories:
            category_dir = self.base_dir / category
            category_dir.mkdir(parents=True, exist_ok=True)
            log.debug(f"Ensured directory exists: {category_dir}")

        DownloadPathManager._ensured_dirs.add(base_key)

    def get_category_path(self, category: str) -> Path:
        """Get the full path for a category directory."""
        return self.base_dir / category

    def get_temp_path(self) -> Path:
        """Get the temp directory path."""
        return self.temp_dir

    def get_save_path(
        self, filename: str, mime_type: Optional[str] = None, category: Optional[str] = None
    ) -> str:
        """
        Get the appropriate save path for a file.

        Args:
            filename: The filename to save
            mime_type: Optional MIME type for better categorization
            category: Optional explicit category override

        Returns:
            Full path where the file should be saved
        """
        if category:
            target_dir = self.get_category_path(category)
        else:
            category = EnhancedCategorizer.categorize(filename, mime_type)
            target_dir = self.get_category_path(category)

        return str(target_dir / filename)

    def get_temp_file_path(self, filename: str) -> str:
        """Get a temp file path for partial downloads."""
        return str(self.temp_dir / f"{filename}.tmp")

    def cleanup_temp_files(self, max_age_hours: int = 24):
        """
        Clean up temporary files older than specified hours.

        Args:
            max_age_hours: Maximum age in hours for temp files to keep
        """
        import time

        current_time = time.time()
        max_age_seconds = max_age_hours * 3600

        cleaned_count = 0
        try:
            for file_path in self.temp_dir.glob("*.tmp"):
                if file_path.is_file():
                    file_age = current_time - file_path.stat().st_mtime
                    if file_age > max_age_seconds:
                        file_path.unlink()
                        cleaned_count += 1
                        log.info(f"Cleaned up temp file: {file_path}")

            if cleaned_count > 0:
                log.info(f"Cleaned up {cleaned_count} temporary files")
        except Exception as e:
            log.error(f"Error cleaning up temp files: {e}")

        return cleaned_count

    def move_from_temp(self, temp_path: str, final_path: str) -> bool:
        """
        Move a file from temp directory to final location.

        Args:
            temp_path: Current temporary file path
            final_path: Final destination path

        Returns:
            True if successful, False otherwise
        """
        try:
            temp_file = Path(temp_path)
            final_file = Path(final_path)

            final_file.parent.mkdir(parents=True, exist_ok=True)

            temp_file.replace(final_file)
            log.info(f"Moved file from temp to final: {temp_path} -> {final_path}")
            return True
        except Exception as e:
            log.error(f"Error moving file from temp: {e}")
            return False


def get_categorized_save_path(
    filename: str, base_dir: Optional[str] = None, mime_type: Optional[str] = None
) -> str:
    """
    Convenience function to get categorized save path.

    Args:
        filename: The filename to save
        base_dir: Base download directory (uses default if not provided)
        mime_type: Optional MIME type for better categorization

    Returns:
        Full path where the file should be saved
    """
    if not base_dir:
        from config.settings import get_download_directory

        base_dir = get_download_directory()

    manager = DownloadPathManager(base_dir)
    return manager.get_save_path(filename, mime_type)


# Backward compatibility alias
FileCategorizer = EnhancedCategorizer
