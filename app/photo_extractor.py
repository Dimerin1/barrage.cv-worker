"""
Photo extractor — extracts candidate images from uploaded resume PDFs.

Uses PyMuPDF (fitz) to pull all embedded images, filters out tiny icons,
and saves candidate photos for user confirmation in the UI.
"""

import os
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger("worker.photo_extractor")


def extract_resume_images(
    pdf_path: str,
    output_dir: str,
    min_size: int = 50,
    max_candidates: int = 6,
) -> list[dict]:
    """
    Extract candidate profile images from a resume PDF.

    Args:
        pdf_path: Path to the resume PDF
        output_dir: Directory to save extracted images
        min_size: Minimum width/height in pixels (filters out tiny icons)
        max_candidates: Maximum number of candidate images to return

    Returns:
        List of dicts: [{path, width, height, aspect_ratio, size_bytes}]
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        logger.error("PyMuPDF not installed. Run: pip install pymupdf")
        return []

    if not os.path.exists(pdf_path):
        logger.error(f"PDF not found: {pdf_path}")
        return []

    os.makedirs(output_dir, exist_ok=True)

    candidates = []

    try:
        doc = fitz.open(pdf_path)

        for page_idx in range(min(doc.page_count, 3)):  # Only check first 3 pages
            page = doc[page_idx]
            images = page.get_images(full=True)

            for img_idx, img_info in enumerate(images):
                xref = img_info[0]
                width = img_info[2]
                height = img_info[3]

                # Filter out tiny images (icons, decorative elements)
                if width < min_size or height < min_size:
                    continue

                # Filter out very wide/narrow images (likely banners, lines)
                aspect = width / height if height > 0 else 0
                if aspect > 3.0 or aspect < 0.3:
                    continue

                try:
                    pix = fitz.Pixmap(doc, xref)

                    # Convert CMYK to RGB if needed
                    if pix.n > 4:
                        pix = fitz.Pixmap(fitz.csRGB, pix)

                    filename = f"candidate_{page_idx}_{img_idx}.png"
                    filepath = os.path.join(output_dir, filename)
                    pix.save(filepath)

                    candidates.append({
                        "path": filepath,
                        "filename": filename,
                        "width": width,
                        "height": height,
                        "aspect_ratio": round(aspect, 2),
                        "size_bytes": os.path.getsize(filepath),
                    })

                    pix = None  # Free memory

                except Exception as e:
                    logger.warning(f"Failed to extract image {xref}: {e}")
                    continue

        doc.close()

    except Exception as e:
        logger.error(f"Failed to process PDF: {e}")
        return []

    # Sort by size (largest first — profile photos are usually bigger than icons)
    candidates.sort(key=lambda x: x["width"] * x["height"], reverse=True)

    # Limit to max_candidates
    candidates = candidates[:max_candidates]

    logger.info(f"Extracted {len(candidates)} candidate images from {pdf_path}")
    return candidates


def get_best_photo_guess(candidates: list[dict]) -> Optional[dict]:
    """
    Best-effort guess at which image is the profile photo.
    Used only for highlighting a suggestion in the UI — user always confirms.

    Heuristic: largest image with aspect ratio closest to 1:1 (square/portrait).
    """
    if not candidates:
        return None

    # Score: prefer large + square-ish
    def score(c):
        area = c["width"] * c["height"]
        squareness = 1.0 - abs(1.0 - c["aspect_ratio"])  # 1.0 = perfect square
        return area * max(squareness, 0.1)

    return max(candidates, key=score)
