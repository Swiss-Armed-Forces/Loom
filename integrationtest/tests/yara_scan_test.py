import json

from utils.fetch_from_api import fetch_files_from_api, get_file_by_name
from utils.upload_asset import upload_asset, upload_many_assets

# The rules these assert against are `pipeline.yara_rules` in
# charts/values-development.yaml, which up.sh applies wherever it selects the dev
# profile. A deployment that configures no rules reports every file as not scanned.
ASSET_LIST = [
    "yara_test_files/marker.txt",
    "yara_test_files/mz_header.bin",
]


def test_yara_tags_match_the_fixture_rules():
    upload_many_assets(asset_names=ASSET_LIST)
    fetch_files_from_api(search_string="*", expected_no_of_files=len(ASSET_LIST))

    # Per file rather than per query: a hit count alone would pass in the world where
    # one file matched both rules and the other matched none.
    assert json.loads(get_file_by_name("marker.txt").raw)["yara_tags"] == [
        "Loom_Fixture_Marker"
    ]
    # Matched on the magic header of a file Tika extracts no text from, which is
    # what scanning the original bytes rather than the extracted text buys.
    assert json.loads(get_file_by_name("mz_header.bin").raw)["yara_tags"] == [
        "Loom_Fixture_MZ_Header"
    ]


def test_a_file_matching_no_rule_is_scanned_and_clean():
    upload_asset("text.txt")

    file = get_file_by_name("text.txt")

    # `yara_scanned` is what separates "scanned, nothing matched" from "not scanned at
    # all": Elasticsearch stores an empty array as no value, so `yara_tags` comes back
    # absent either way and asserting on it alone would pass in both worlds.
    raw = json.loads(file.raw)
    assert raw.get("yara_scanned") is True, "the file was not scanned at all"
    assert raw.get("yara_tags", []) == []
    # And the same distinction from the search bar, which is where an analyst asks it.
    fetch_files_from_api(search_string="yara_scanned:true AND NOT yara_tags:*")
