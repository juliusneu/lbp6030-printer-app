"""Document -> printer job, shared by the command line (cli.py) and the printer app (server.py)."""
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


def stream_job(path, tmpdir, content_type="application/pdf", media="iso_a4_210x297mm", media_type="stationery",
               copies=1, collate=True, toner_save=False, options=None, job_name="document", user="user",
               host_name="lbp6030-printer-app", renderer="auto", fit=True, max_sheets=100, page_ranges=None,
               stop=lambda: False, time_bytes=None):
    """returns (page count, generator of the job in pieces, see jobwriter.job_stream): the first page is sent while
    the next is encoded. Collated copies send the whole job again (the same pieces), each copy a complete job."""
    count, pages, done = _pages(path, content_type, media, copies, tmpdir, renderer, fit, max_sheets, page_ranges)
    collated = copies > 1 and collate

    def pieces():
        kept = []
        for piece in pipeline.stream_gray(pages, media=media, media_type=media_type, copies=1 if collated else copies,
                                          options=options, toner_save=toner_save, stop=stop, job_name=job_name,
                                          user=user, host=host_name, time_bytes=time_bytes):
            if collated:
                kept.append(piece)
            yield piece
            del piece                      # not kept while the next page is encoded
        if not done[0] and not stop():
            raise ValueError("the document has no pages")
        for _ in range(copies - 1 if collated else 0):
            size = sheets = 0
            for data, n, end in kept:
                if not end and stop():        # end this copy after the pages so far
                    if size:
                        yield jobwriter.trailer(sheets, size), 0, True
                    return
                yield data, n, end
                size, sheets = size + len(data), sheets + n
    return count, pieces()
