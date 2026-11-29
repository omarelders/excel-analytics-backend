import math
import zipfile
import pandas as pd


# Keywords (Arabic & English) identifying columns that must be read as strings
# so leading zeros (e.g. 010...) and >=16-digit IDs are never corrupted by float64.
_STRING_COLUMN_KEYWORDS = (
    "الكود",
    "هاتف",
    "موبايل",
    "جوال",
    "بريدي",
    "مرجعي",
    "code",
    "phone",
    "mobile",
    "postal",
    "zip",
    "reference",
    "tracking",
)


def _normalize_col(value) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def _mojibake_variants(text: str) -> tuple[str, ...]:
    variants = [text]
    try:
        variants.append(text.encode("utf-8").decode("latin1"))
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    try:
        variants.append(text.encode("latin1").decode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return tuple(variants)


def build_str_dtype_map(columns) -> dict:
    """Return a pandas dtype map forcing identifier/phone/postal/reference columns to str."""
    dtype_map = {}
    for raw_col in columns:
        norm = _normalize_col(raw_col)
        if not norm:
            continue
        candidates = [v.lower() for v in _mojibake_variants(norm)]
        if any(kw in cand for cand in candidates for kw in _STRING_COLUMN_KEYWORDS):
            dtype_map[raw_col] = str
    return dtype_map


def validate_xlsx_zip_safety(
    file_path: str,
    max_uncompressed_bytes: int = 50 * 1024 * 1024,
    max_entries: int = 500,
    max_ratio: int = 100,
) -> None:
    """Inspect .xlsx ZIP archive metadata and reject decompression bombs before parsing."""
    try:
        zf_ctx = zipfile.ZipFile(file_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("Invalid or corrupted Excel (.xlsx) archive.") from exc

    with zf_ctx as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Excel archive is empty.")
        if len(infos) > max_entries:
            raise ValueError(f"Excel archive contains too many entries (max {max_entries}).")

        total_uncompressed = 0
        total_compressed = 0
        # Only enforce ratio checks above 64KB to avoid false positives on tiny repetitive XML headers.
        ratio_floor_bytes = 64 * 1024

        for info in infos:
            uncompressed = info.file_size
            compressed = info.compress_size
            if uncompressed < 0 or compressed < 0:
                raise ValueError("Excel archive contains invalid entry metadata.")
            if uncompressed > 0 and compressed == 0:
                raise ValueError("Excel archive contains suspicious compressed entry.")

            total_uncompressed += uncompressed
            total_compressed += compressed

            if total_uncompressed > max_uncompressed_bytes:
                raise ValueError("Excel file exceeds maximum allowed uncompressed size.")
            if (
                compressed > 0
                and uncompressed > ratio_floor_bytes
                and (uncompressed / compressed) > max_ratio
            ):
                raise ValueError("Excel archive compression ratio exceeds safety limit.")

        if (
            total_compressed > 0
            and total_uncompressed > ratio_floor_bytes
            and (total_uncompressed / total_compressed) > max_ratio
        ):
            raise ValueError("Excel archive overall compression ratio exceeds safety limit.")


def parse_excel(file_path: str):
    """
    Validates archive safety, reads an Excel file (preserving string identifiers/phones),
    and returns its columns and cleaned rows.
    """
    validate_xlsx_zip_safety(file_path)

    try:
        header_df = pd.read_excel(file_path, engine="openpyxl", nrows=0)
        dtype_map = build_str_dtype_map(header_df.columns)
        df = pd.read_excel(
            file_path,
            engine="openpyxl",
            dtype=dtype_map if dtype_map else None,
        )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Failed to read Excel workbook: {exc}") from exc

    columns = list(df.columns)
    raw_data = df.to_dict(orient="records")

    cleaned_data = []
    for row in raw_data:
        clean_row = {}
        for key, value in row.items():
            if value is None or value is pd.NaT:
                clean_row[key] = None
            elif isinstance(value, float) and not math.isfinite(value):
                clean_row[key] = None
            else:
                clean_row[key] = value
        cleaned_data.append(clean_row)

    return {
        "columns_found": columns,
        "preview_data": cleaned_data,
        "total_rows": len(df),
    }
