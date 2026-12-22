import pytest

from pawgrab.engine.table_extractor import extract_tables


class TestExtractTables:
    def test_basic_table(self):
        html = """<table>
  <thead><tr><th>Name</th><th>Age</th></tr></thead>
  <tbody>
    <tr><td>Alice</td><td>30</td></tr>
    <tr><td>Bob</td><td>25</td></tr>
  </tbody>
</table>"""
        tables = extract_tables(html)
        assert len(tables) == 1
        t = tables[0]
        assert t["headers"] == ["Name", "Age"]
        assert t["row_count"] == 2
        assert t["column_count"] == 2
        assert t["rows"][0] == {"Name": "Alice", "Age": "30"}
        assert t["rows"][1] == {"Name": "Bob", "Age": "25"}

    def test_caption(self):
        html = """<table>
  <caption>Employee Data</caption>
  <tr><th>ID</th><th>Role</th></tr>
  <tr><td>1</td><td>Engineer</td></tr>
</table>"""
        assert extract_tables(html)[0]["caption"] == "Employee Data"

    def test_th_rows_without_thead(self):
        html = """<table>
  <tr><th>Col1</th><th>Col2</th></tr>
  <tr><td>val1</td><td>val2</td></tr>
</table>"""
        t = extract_tables(html)[0]
        assert t["headers"] == ["Col1", "Col2"]
        assert t["row_count"] == 1

    def test_multiple_tables_indexed(self):
        html = """
<table><tr><th>A</th></tr><tr><td>1</td></tr></table>
<table><tr><th>B</th></tr><tr><td>2</td></tr></table>
"""
        tables = extract_tables(html)
        assert len(tables) == 2
        assert tables[0]["index"] == 0
        assert tables[1]["index"] == 1

    def test_select_by_index(self):
        html = """
<table><tr><th>First</th></tr><tr><td>a</td></tr></table>
<table><tr><th>Second</th></tr><tr><td>b</td></tr></table>
"""
        tables = extract_tables(html, table_index=1)
        assert len(tables) == 1
        assert tables[0]["headers"] == ["Second"]

    def test_index_out_of_range(self):
        assert extract_tables("<table><tr><td>only one</td></tr></table>", table_index=5) == []

    @pytest.mark.parametrize(
        "html",
        [
            "<html><body><p>No tables here</p></body></html>",
            "",
        ],
    )
    def test_no_tables_returns_empty(self, html):
        assert extract_tables(html) == []

    def test_raw_rows_populated(self):
        html = """<table>
  <tr><th>X</th><th>Y</th></tr>
  <tr><td>1</td><td>2</td></tr>
</table>"""
        assert extract_tables(html)[0]["raw_rows"] == [["1", "2"]]

    def test_no_headers(self):
        html = """<table>
  <tbody>
    <tr><td>a</td><td>b</td></tr>
    <tr><td>c</td><td>d</td></tr>
  </tbody>
</table>"""
        t = extract_tables(html)[0]
        assert t["headers"] == []
        assert t["raw_rows"] == [["a", "b"], ["c", "d"]]

    def test_partial_row_maps_available_headers(self):
        html = """<table>
  <tr><th>A</th><th>B</th><th>C</th></tr>
  <tr><td>x</td><td>y</td></tr>
</table>"""
        row = extract_tables(html)[0]["rows"][0]
        assert row["A"] == "x"
        assert row["B"] == "y"


def test_hostile_spans_do_not_exhaust_memory():
    html = '<table><tr><td colspan="99999999" rowspan="99999999">a</td></tr><tr><td>b</td></tr></table>'
    assert sum(len(row) for table in extract_tables(html) for row in table["rows"]) < 100_000


def test_cell_words_stay_apart():
    tables = extract_tables("<table><tr><th>k</th></tr><tr><td><p>one</p><p>two</p></td></tr></table>")
    assert tables[0]["rows"][0] == {"k": "one two"}
