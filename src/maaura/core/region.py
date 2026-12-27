"""区服元数据与资源回落规则。"""

from dataclasses import dataclass
from datetime import timedelta, timezone
from pathlib import Path, PureWindowsPath

from maaura.core.paths import ocr_model_dir

DEFAULT_REGION_ID = 'tw'


@dataclass(frozen=True, slots=True)
class RegionProfile:
    id: str
    label: str
    package_name: str
    utc_offset_hours: int
    ocr_model_subdir: str
    locale_file: str
    reset_hour: int = 5
    official_apk_hosts: tuple[str, ...] = ()

    @property
    def timezone(self) -> timezone:
        return timezone(timedelta(hours=self.utc_offset_hours))


REGIONS: dict[str, RegionProfile] = {
    'tw': RegionProfile('tw', '繁中服', 'com.komoe.umamusumeofficial', 8, 'tw', 'locales/tw.json',
                        official_apk_hosts=('pkg-uma.komoejoy.com',)),
    'cn': RegionProfile('cn', '国服', 'com.bilibili.umamusu', 8, 'cn', 'locales/cn.json'),
    'jp': RegionProfile('jp', '日服', 'jp.co.cygames.umamusume', 9, 'jp', 'locales/jp.json'),
}


def get_region(region_id: str | None = None) -> RegionProfile:
    if region_id is None:
        return REGIONS[DEFAULT_REGION_ID]
    if not isinstance(region_id, str) or region_id.lower() not in REGIONS:
        raise ValueError(f'region_id={region_id!r}，期望 tw、cn 或 jp')
    return REGIONS[region_id.lower()]


def list_regions() -> tuple[RegionProfile, ...]:
    return tuple(REGIONS.values())


def resolve_template_path(templates_root: Path, rel_path: str, *, region: str = DEFAULT_REGION_ID) -> Path:
    profile = get_region(region)
    if not isinstance(rel_path, str) or not rel_path.strip() or '\0' in rel_path:
        raise ValueError(f'rel_path={rel_path!r}，期望非空模板相对路径')
    # 在非 Windows 主机上也拒绝盘符、反斜杠穿越及 NTFS 数据流。
    relative = PureWindowsPath(rel_path)
    if relative.anchor or not relative.parts or '..' in relative.parts or ':' in rel_path:
        raise ValueError(f'rel_path={rel_path!r}，期望模板目录内的相对路径')
    root = templates_root.resolve()
    for layer in (profile.id, 'shared', ''):
        candidate = templates_root / layer / rel_path
        if not candidate.resolve().is_relative_to(root):
            raise ValueError(f'rel_path={rel_path!r}，解析结果须位于 {root} 内')
        if candidate.is_file():
            return candidate
    return templates_root / rel_path


def resolve_ocr_model_dir(region: str = DEFAULT_REGION_ID, *, root: Path | None = None) -> Path:
    base = ocr_model_dir(root)
    specific = base / get_region(region).ocr_model_subdir
    return specific if specific.is_dir() else base
