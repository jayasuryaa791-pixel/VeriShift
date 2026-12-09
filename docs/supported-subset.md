# Initial supported-subset proposal

Confirm against the selected sample and actual compiler before claiming support.

Potential initial subset: one source file/program; ASCII; batch stdin/stdout; WORKING-STORAGE; PIC 9(n), PIC X(n); ACCEPT, DISPLAY, MOVE, COMPUTE, IF/ELSE/END-IF, STOP RUN. Add scaled decimals only after numeric probes.

Reject/mark unknown initially: COPY, CALL, subprograms, CICS, DB2, JCL, indexed/relative file I/O, screen sections, COMP/COMP-3, edited pictures, SORT, report writer, continuation lines.

Scanner statuses must be SUPPORTED, UNSUPPORTED or UNKNOWN. Successful compilation does not prove scanner understanding.
