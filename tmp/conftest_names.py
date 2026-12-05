"""Print each test outcome to a file, avoiding the lost-output race."""

import pathlib

OUT = pathlib.Path(__file__).with_name("names.log")


def pytest_runtest_logreport(report):
    if report.when == "call" and report.failed:
        with OUT.open("a", encoding="utf-8") as fh:
            fh.write("FAILED %s\n" % report.nodeid)
