"""The real Scrapling connector, for tests that were written for the urllib one. Those say `rows=True`; this
says it in selectors. Nothing else is different, so the same tests judge both."""

from isolate import event
from fixture_connectors import ROWS, TITLE
from gunsmith_core.connectors.web_scrapling import Options, ScraplingWeb, read_options


class FixtureScrapling(ScraplingWeb):
    def drive(self, run):
        event(driver="scrapling")
        return super().drive(run)

    def options(self, job) -> Options:
        given = dict(job.options)
        given.setdefault("fields", TITLE)
        given.setdefault("list", "#list")
        if given.get("detail_links") is True:
            given["detail_links"] = "article a[href]"
        if given.get("rows") is True:
            given["rows"] = ROWS
        return read_options(given, job.fields)
