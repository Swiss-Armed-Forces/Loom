from functools import cache
from pathlib import Path
from subprocess import PIPE, STDOUT, CalledProcessError, run
from typing import IO

from worker.index_file.extractor.base import (
    ExtractNotSupported,
    NamedFileExtractorBase,
)


@cache
def export_object_protocols() -> tuple[str, ...]:
    """Report the dissectors this tshark can carve transferred objects out of.

    Which dissectors have an export-objects tap differs between tshark
    releases, and tshark refuses the whole invocation when asked for one it
    does not know, so the set is read from the binary instead of being listed
    here. `--export-objects help` prints one indented name per line under a
    header line, and exits successfully.

    Returns:
      the names accepted by `--export-objects`, in the order tshark lists them
    """
    listing = run(
        ["tshark", "--export-objects", "help"],
        check=True,
        stdout=PIPE,
        stderr=STDOUT,
        text=True,
    )
    indented = (
        line.split() for line in listing.stdout.splitlines() if line[:1].isspace()
    )
    return tuple(words[0] for words in indented if words)


class PcapExtractor(NamedFileExtractorBase):
    def extract_file(
        self, fileobj: IO[bytes], file_type: str, out_dir: str, out_content: IO[bytes]
    ):  # pylint: disable=duplicate-code
        # Only process actual PCAP files. While tshark can technically read
        # other file types (e.g., images like GIF), we don't want to process
        # them as they're not network captures.
        # Example: tshark -r image.gif will output "MIME_FILE (GIF89a)" but this isn't useful.
        if file_type not in ["application/vnd.tcpdump.pcap"]:
            raise ExtractNotSupported(f"Not a supported file_type: {file_type}")

        cmd = [
            "tshark",
            "-r",
            fileobj.name,
        ]

        # One directory per protocol: an object is named after whatever the
        # dissector took for its filename, so two protocols carving the same name
        # out of one capture would otherwise land beside each other as `name` and
        # `name(1)`. The directory becomes part of the attachment's name, which is
        # what says which dissector produced it. tshark creates them itself.
        for protocol in export_object_protocols():
            cmd.extend(["--export-objects", f"{protocol},{Path(out_dir, protocol)}"])

        try:
            run(
                cmd,
                check=True,
                stdout=out_content,
            )
        except CalledProcessError as ex:
            raise ExtractNotSupported from ex
