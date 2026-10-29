"""Document -> printer job, shared by the command line (cli.py) and the printer app (server.py)."""
import itertools
import tempfile

from . import jobwriter, pipeline, render


def _pages(path, content_type, media, copies, tmpdir, renderer, fit, max_sheets, page_ranges):
    """(page count, pages fitted to the paper, [pages read so far]); documents needing more than max_sheets sheets
    are refused before anything is rendered"""
    paper_w, paper_h = jobwriter.PAPER[media][2:4]
    count, pages = render.iter_document(path, content_type, paper_w, paper_h, tmpdir, renderer, fit=fit,
                                        page_ranges=page_ranges, max_pages=max_sheets // copies)
    if count * copies > max_sheets:
        raise ValueError(f"{count} page(s) x {copies} copies is more than {max_sheets} sheets")
    done = [0]

    def counted():
        for page in pages:
            done[0] += 1
            if done[0] * copies > max_sheets:
                raise ValueError(f"more than {max_sheets} sheets")
            yield page
            del page                       # not kept while the next page is read
    return count, counted(), done


def make_job(path, content_type="application/pdf", media="iso_a4_210x297mm", media_type="stationery", copies=1,
             collate=True, toner_save=False, options=None, job_name="document", user="user",
             host_name="lbp6030-printer-app", renderer="auto", fit=True, max_sheets=100, page_ranges=None):
    """returns (job bytes, number of pages in the document), the whole document as one job"""
    with tempfile.TemporaryDirectory() as td:
        _, pages, done = _pages(path, content_type, media, copies, td, renderer, fit, max_sheets, page_ranges)
        job = pipeline.build_gray(pages, media=media, media_type=media_type, copies=copies, collate=collate,
                                  options=options, toner_save=toner_save, job_name=job_name, user=user,
                                  host=host_name)
    if not done[0]:
        raise ValueError("the document has no pages")
    return job, done[0]


def iter_jobs(path, tmpdir, content_type="application/pdf", media="iso_a4_210x297mm", media_type="stationery",
              copies=1, collate=True, toner_save=False, options=None, job_name="document", user="user",
              host_name="lbp6030-printer-app", renderer="auto", fit=True, max_sheets=100, page_ranges=None,
              most=16):
    """returns (page count, generator of job bytes): the document as consecutive jobs of 1, 2, 4 ... `most`
    pages, so the first pages print while the rest is encoded. Each is a complete job, since a job's header carries
    its size and page count. Collated copies send all of them again."""
    count, pages, done = _pages(path, content_type, media, copies, tmpdir, renderer, fit, max_sheets, page_ranges)
    collated = copies > 1 and collate

    def jobs():
        kept, size = [], 1
        while True:
            before = done[0]
            job = pipeline.build_gray(itertools.islice(pages, size), media=media, media_type=media_type,
                                      copies=1 if collated else copies, collate=False, options=options,
                                      toner_save=toner_save, job_name=job_name, user=user, host=host_name)
            if done[0] == before:          # no pages left
                break
            if collated:
                kept.append(job)
            yield job
            size = min(2 * size, most)
        if not done[0]:
            raise ValueError("the document has no pages")
        for _ in range(copies - 1 if collated else 0):
            yield from kept
    return count, jobs()
