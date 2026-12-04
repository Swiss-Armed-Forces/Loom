<?xml version="1.0" encoding="UTF-8"?>
<properties>
  <server>
    <params>
      <!-- run each parse in an isolated forked child JVM so that crashes/OOMs
          and taskTimeoutMillis kills cannot affect the main server process -->
      <noFork>false</noFork>
      <!-- maximum time to allow per parse before killing the forked child JVM
          and all subprocesses (e.g. ImageMagick convert) it spawned -->
      <taskTimeoutMillis>{{ .taskTimeoutMillis }}</taskTimeoutMillis>
      <!-- put the parser's own exception in the response body. tika reports a
          parse that ran out of scratch space under the same 422 it refuses a
          document with, and the message is the only thing telling the two
          apart: classify_tika_http_error in the worker reads it to decide
          whether the file is worth retrying. The cost is that every client of
          this service sees java stack traces, which is within a deployment
          whose users are all trusted and which is never publicly exposed -->
      <returnStackTrace>true</returnStackTrace>
      <!-- the forked command line is assembled from these args alone: none of
          the server JVM's own flags carry over, so the heap that every parse
          allocates from has to be set here -->
      <forkedJvmArgs>
        {{- range .forkedJvmArgs }}
        <arg>{{ . }}</arg>
        {{- end }}
      </forkedJvmArgs>
    </params>
  </server>
  <parsers>

    <parser class="org.apache.tika.parser.DefaultParser">
        <mime-exclude>application/vnd.ms-outlook-pst</mime-exclude>
        <mime-exclude>application/vnd.tcpdump.pcap</mime-exclude>
    </parser>

    <parser class="org.apache.tika.parser.pdf.PDFParser">
      <params>
        <param name="extractInlineImages" type="bool">true</param>
      </params>
    </parser>

    <!-- Do not use the pst parser, we have implemented our own pst extraction
        The default apache tika pst parser does not work very well. -->
    <parser class="org.apache.tika.parser.mbox.OutlookPSTParser">
      <mime-exclude>application/vnd.ms-outlook-pst</mime-exclude>
    </parser>

    <!-- TesseractOCRParser with image preprocessing enabled -->
    <parser class="org.apache.tika.parser.ocr.TesseractOCRParser">
      <params>
        <!-- Enable image preprocessing (requires ImageMagick) -->
        <param name="enableImagePreprocessing" type="bool">true</param>
        <!-- Enable rotation detection (requires Python 3 + scikit-image + numpy) -->
        <param name="applyRotation" type="bool">true</param>
      </params>
    </parser>

  </parsers>
</properties>
