from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from hashlib import sha256
from json import dumps
from logging import getLogger
from os import walk
from pathlib import Path
from re import search
from typing import TYPE_CHECKING

from .workspace import WorkspaceFigure, WorkspaceFile, WorkspaceSession

if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter
    from docling_core.types.doc import DoclingDocument, PictureItem
    from llama_index.core import Document

logger = getLogger(__name__)

CODE_EXTENSIONS = frozenset({
    ".py", ".sh", ".bash", ".js", ".jsx", ".ts", ".tsx", ".sql",
    ".go", ".java", ".yaml", ".yml", ".json", ".toml",
})
DEPLOYMENT_EXTENSIONS = CODE_EXTENSIONS | {".tf", ".hcl", ".md", ".txt"}
DEPLOYMENT_FILENAMES = frozenset({"Dockerfile", "Containerfile", "Makefile"})
DOCUMENT_EXTENSIONS = frozenset({
    ".md", ".rst", ".txt", ".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".tsv",
})
DOCLING_EXTENSIONS = frozenset({".pdf", ".docx", ".pptx", ".xlsx"})
SKIP_DIRECTORIES = frozenset({
    ".git", ".terraform", ".venv", "__pycache__", "node_modules", "logo", "logos",
    "venv", "vendor", "data", "datasets", "build", "dist", "output", "outputs",
    "artifacts", "cache", "caches", "secrets", "credentials",
})
DOCUMENT_DIRECTORIES = frozenset({"doc", "docs", "documentation"})
DEPLOYMENT_DIRECTORIES = frozenset({"infra", "deploy", "deployment", "terraform", "k8s", "helm", ".github"})
SENSITIVE_FILENAME = r"(?:^|[._-])(?:secrets?|credentials?|service[._-]?account|tfstate|tfvars)(?:[._-]|$)"


def decorative_figure_references(
    figures: Iterable[WorkspaceFigure],
    title_pages: frozenset[int] = frozenset({1}),
) -> set[str]:
    """Find cover artwork and repeated header/footer images in one document."""
    excluded: set[str] = set()
    repeated = defaultdict(list)
    for figure in figures:
        if search(r"\b(?:architecture|topology|deployment diagram)\b", figure.caption.lower()):
            continue
        if figure.page in title_pages:
            excluded.add(figure.reference)

        left, top, right, bottom = figure.bounds
        if figure.fingerprint and (bottom <= 0.12 or top >= 0.88):
            position = tuple(round(value, 2) for value in (left, top, right, bottom))
            repeated[figure.fingerprint, position].append(figure)

    for matches in repeated.values():
        if len({figure.page for figure in matches}) > 1:
            excluded.update(figure.reference for figure in matches)
    return excluded


def discover_workspace_files(workspace_root: Path) -> list[WorkspaceFile]:
    """Find supported project files throughout the workspace and label their evidence."""
    root = _workspace_root(workspace_root)
    files = []
    for path in _find_files(root, DEPLOYMENT_EXTENSIONS | DOCUMENT_EXTENSIONS, DEPLOYMENT_FILENAMES):
        relative = path.relative_to(root)
        directory = relative.parts[0].lower() if len(relative.parts) > 1 else ""
        suffix = path.suffix.lower()
        if suffix in {".csv", ".tsv", ".xlsx"} and directory not in DOCUMENT_DIRECTORIES:
            continue
        filename = path.name.lower()
        if (
            suffix in {".tf", ".hcl"}
            or filename.startswith(("dockerfile", "containerfile", "cloudbuild"))
            or filename == "makefile"
            or (directory in DEPLOYMENT_DIRECTORIES and suffix not in DOCUMENT_EXTENSIONS)
        ):
            category = "infra"
        elif suffix in DOCUMENT_EXTENSIONS:
            category = "docs"
        else:
            category = "application"
        files.append(WorkspaceFile(path, relative.as_posix(), category))
    return files


def discover_terraform_files(workspace_root: Path) -> list[Path]:
    """Find .tf files under the workspace's top-level infra/."""
    return _find_files(_workspace_root(workspace_root) / "infra", {".tf"})


def load_workspace(workspace: WorkspaceSession) -> list[Document]:
    """Load source text and locally parsed document items for the indexer."""
    from llama_index.core import Document

    documents = []
    converter = None
    files = discover_workspace_files(workspace.root) if workspace.root is not None else []
    for file in files:
        if file.path.suffix.lower() in DOCLING_EXTENSIONS:
            try:
                if converter is None:
                    converter = _new_docling_converter()
                parsed_documents = _load_docling_documents(file, converter)
                if parsed_documents:
                    documents.extend(parsed_documents)
                    continue
                logger.warning("Docling returned no indexable items for %s; trying text fallback", file.source)
            except Exception as exc:  # noqa: BLE001 - isolate third-party failures to a single file.
                logger.warning("Docling could not parse %s (%s); trying text fallback",
                               file.source, type(exc).__name__)

        try:
            text = _read_workspace_text(file.path)
        except Exception as exc:  # noqa: BLE001 - a corrupt document must not stop discovery.
            logger.warning("Could not read workspace file %s: %s", file.source, type(exc).__name__)
            continue

        if text.strip():
            documents.append(Document(
                text=text,
                metadata={"source": file.source, "category": file.category},
            ))

    return documents


def _new_docling_converter() -> DocumentConverter:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    return DocumentConverter(format_options={
        InputFormat.PDF: PdfFormatOption(pipeline_options=PdfPipelineOptions(
            generate_page_images=True,
            enable_remote_services=False,
        )),
    })


def _load_docling_documents(file: WorkspaceFile, converter: DocumentConverter) -> list[Document]:
    from docling_core.types.doc import PictureItem, TableItem
    from llama_index.core import Document

    parsed = converter.convert(file.path).document
    items = [item for item, _ in parsed.iterate_items()]
    figures = [
        _describe_docling_figure(item, parsed)
        for item in items if isinstance(item, PictureItem) and item.prov
    ]
    excluded = decorative_figure_references(figures)
    documents = []
    for item in items:
        regions = getattr(item, "prov", [])
        metadata = {
            "source": file.source,
            "source_path": str(file.path),
            "category": file.category,
            "kind": item.label.value,
            "reference": item.self_ref,
        }
        if regions:
            metadata["page"] = regions[0].page_no
            metadata["regions"] = dumps([region.model_dump(mode="json") for region in regions])

        if isinstance(item, PictureItem):
            if item.self_ref in excluded or not regions:
                continue
            text = item.caption_text(parsed) or f"Figure on page {regions[0].page_no}"
        elif isinstance(item, TableItem):
            text = item.export_to_markdown(doc=parsed)
        else:
            text = getattr(item, "text", "")

        if text.strip():
            documents.append(Document(
                text=text,
                metadata=metadata,
                excluded_embed_metadata_keys=list(metadata),
                excluded_llm_metadata_keys=["source_path", "regions"],
            ))
    return documents


def _describe_docling_figure(item: PictureItem, parsed: DoclingDocument) -> WorkspaceFigure:
    provenance = item.prov[0]
    page = parsed.pages.get(provenance.page_no)
    caption = item.caption_text(parsed)
    if page is None:
        return WorkspaceFigure(item.self_ref, provenance.page_no, caption, (0, 0, 1, 1))

    width, height = page.size.width, page.size.height
    bbox = provenance.bbox.to_top_left_origin(height)
    image = item.get_image(parsed)
    return WorkspaceFigure(
        reference=item.self_ref,
        page=provenance.page_no,
        caption=caption,
        bounds=(bbox.l / width, bbox.t / height, bbox.r / width, bbox.b / height),
        fingerprint=sha256(image.tobytes()).hexdigest() if image is not None else None,
    )


def _read_workspace_text(path: Path) -> str:
    match path.suffix.lower():
        case ".pdf":
            from pypdf import PdfReader

            with path.open("rb") as stream:
                pages = PdfReader(stream).pages
                return "\n\n".join(
                    f"Page {number}\n{text}"
                    for number, page in enumerate(pages, start=1)
                    if (text := page.extract_text()).strip()
                )
        case ".docx":
            from docx import Document

            document = Document(path)
            blocks = [paragraph.text for paragraph in document.paragraphs]
            for table in document.tables:
                blocks.extend("\t".join(cell.text for cell in row.cells) for row in table.rows)
            return "\n".join(blocks)
        case ".pptx":
            from pptx import Presentation

            slides = []
            for number, slide in enumerate(Presentation(path).slides, start=1):
                blocks = []
                for shape in slide.shapes:
                    if shape.has_text_frame and shape.text.strip():
                        blocks.append(shape.text)
                    if shape.has_table:
                        blocks.extend(
                            "\t".join(cell.text for cell in row.cells) for row in shape.table.rows
                        )
                if any(block.strip() for block in blocks):
                    slides.append("\n".join([f"Slide {number}", *blocks]))
            return "\n\n".join(slides)
        case ".xlsx":
            from openpyxl import load_workbook

            workbook = load_workbook(path, read_only=True, data_only=True, keep_links=False)
            try:
                sheets = []
                for sheet in workbook.worksheets:
                    rows = [
                        "\t".join("" if value is None else str(value) for value in row)
                        for row in sheet.iter_rows(values_only=True)
                        if any(value is not None for value in row)
                    ]
                    if rows:
                        sheets.append("\n".join([f"Sheet: {sheet.title}", *rows]))
                return "\n\n".join(sheets)
            finally:
                workbook.close()
        case _:
            return path.read_text(encoding="utf-8-sig")


def _workspace_root(path: Path) -> Path:
    root = path.resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    return root


def _find_files(
    directory: Path,
    extensions: set[str] | frozenset[str],
    filenames: frozenset[str] = frozenset(),
) -> list[Path]:
    if directory.is_symlink() or not directory.is_dir():
        return []

    files: list[Path] = []
    for current, subdirectories, names in walk(directory):
        current_path = Path(current)
        subdirectories[:] = [
            name for name in subdirectories
            if name.lower() not in SKIP_DIRECTORIES
            and (not name.startswith(".") or name == ".github")
            and not (current_path / name).is_symlink()
        ]
        for name in names:
            path = current_path / name
            lower_name = name.lower()
            if lower_name.startswith(".") or search(SENSITIVE_FILENAME, lower_name):
                continue
            container_variant = bool(filenames) and lower_name.startswith(("dockerfile.", "containerfile."))
            if name not in filenames and not container_variant and path.suffix.lower() not in extensions:
                continue
            if not path.is_symlink() and path.is_file():
                files.append(path)

    return sorted(files)
