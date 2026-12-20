"""Parse a public architecture PDF locally and verify indexed citations."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc import PictureItem, TableItem
from llama_index.core import Document, MockEmbedding
from llama_index.core.vector_stores import MetadataFilter, MetadataFilters

from cloud_architect.services.ephemeral_index import build_ephemeral_index
from cloud_architect.services.workspace import WorkspaceFigure
from cloud_architect.services.workspace_loader import decorative_figure_references


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pages", nargs=2, type=int, required=True)
    parser.add_argument("--source-url")
    parser.add_argument("--native", action="store_true", help="Run Docling without layout model weights.")
    args = parser.parse_args()
    source_path = args.pdf.resolve(strict=True)
    args.output.mkdir(parents=True, exist_ok=True)

    options = PdfPipelineOptions(
        generate_page_images=True, images_scale=1.5, enable_remote_services=False,
    )
    pdf_format = PdfFormatOption(pipeline_options=options)
    if args.native:
        from docling.datamodel.pipeline_options import NativePdfPipelineOptions
        from docling.pipeline.native_pdf_pipeline import NativePdfPipeline

        pdf_format = PdfFormatOption(
            pipeline_cls=NativePdfPipeline,
            pipeline_options=NativePdfPipelineOptions(generate_page_images=True, images_scale=1.5),
        )
    converter = DocumentConverter(format_options={InputFormat.PDF: pdf_format})
    parsed = converter.convert(source_path, page_range=tuple(args.pages)).document
    for page_no, page in parsed.pages.items():
        if page.image is not None:
            page.image.pil_image.save(args.output / f"page-{page_no}.png")

    figures = []
    for item, _ in parsed.iterate_items():
        if not isinstance(item, PictureItem) or not item.prov:
            continue
        provenance = item.prov[0]
        page_size = parsed.pages[provenance.page_no].size
        bounds = provenance.bbox.to_top_left_origin(page_size.height)
        image = item.get_image(parsed)
        figures.append(WorkspaceFigure(
            reference=item.self_ref,
            page=provenance.page_no,
            caption=item.caption_text(parsed),
            bounds=(bounds.l / page_size.width, bounds.t / page_size.height,
                    bounds.r / page_size.width, bounds.b / page_size.height),
            fingerprint=sha256(image.tobytes()).hexdigest() if image is not None else None,
        ))

    excluded_figures = decorative_figure_references(figures)
    documents = []
    for item, _ in parsed.iterate_items():
        if not getattr(item, "prov", None):
            continue
        if isinstance(item, PictureItem) and item.self_ref in excluded_figures:
            continue
        provenance = item.prov[0]
        page = provenance.page_no
        reference = item.self_ref
        metadata = {
            "source": str(args.pdf),
            "source_path": str(source_path),
            "page": page,
            "reference": reference,
            "kind": item.label.value,
            "page_link": f"{source_path.as_uri()}#page={page}",
            "regions": json.dumps([region.model_dump(mode="json") for region in item.prov]),
        }
        if args.source_url:
            metadata["source_url"] = f"{args.source_url}#page={page}"

        if isinstance(item, (PictureItem, TableItem)):
            image = item.get_image(parsed)
            if image is not None:
                crop = args.output / f"page-{page}-{reference.removeprefix('#/').replace('/', '-')}.png"
                image.save(crop)
                metadata["crop_path"] = str(crop.resolve())

        if isinstance(item, PictureItem):
            text = item.caption_text(parsed) or f"Diagram or image on page {page}"
        elif isinstance(item, TableItem):
            text = item.export_to_markdown(doc=parsed)
        else:
            text = getattr(item, "text", "")
        if text.strip():
            documents.append(Document(
                text=text, metadata=metadata, excluded_embed_metadata_keys=list(metadata),
            ))

    # Mock embeddings test the citation round trip without benchmarking semantic search.
    index = build_ephemeral_index(documents, MockEmbedding(embed_dim=8))
    verified = []
    for document in documents:
        metadata = document.metadata
        if metadata["kind"] not in {"picture", "table"}:
            continue
        hits = index.as_retriever(filters=MetadataFilters(filters=[
            MetadataFilter(key="reference", value=metadata["reference"]),
        ])).retrieve(document.text[:160])
        assert hits and hits[0].node.metadata == metadata, metadata["reference"]
        verified.append(hits[0].node.metadata)

    (args.output / "verified-references.json").write_text(
        json.dumps(verified, indent=2), encoding="utf-8",
    )
    print(f"Indexed {len(documents)} items; verified {len(verified)} figure/table references.")
    print(f"Excluded {len(excluded_figures)} decorative figures.")


if __name__ == "__main__":
    main()
