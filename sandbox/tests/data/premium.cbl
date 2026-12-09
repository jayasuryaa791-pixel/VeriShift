       IDENTIFICATION DIVISION.
       PROGRAM-ID. PREMIUM.
      * ILLUSTRATIVE test program written for runner tests.
      * NOT the team's selected sample (Phase 0 is still open).
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT IN-FILE ASSIGN TO "INFILE"
               ORGANIZATION IS LINE SEQUENTIAL.
       DATA DIVISION.
       FILE SECTION.
       FD  IN-FILE.
       01  IN-REC.
           05 IN-BALANCE PIC 9(7)V99.
       WORKING-STORAGE SECTION.
       01  WS-FLAG PIC X VALUE "N".
       01  WS-EOF  PIC X VALUE "N".
       PROCEDURE DIVISION.
       MAIN-PARA.
           OPEN INPUT IN-FILE
           READ IN-FILE AT END MOVE "Y" TO WS-EOF END-READ
           IF WS-EOF = "N"
              IF IN-BALANCE >= 1000.00
                 MOVE "Y" TO WS-FLAG
              ELSE
                 MOVE "N" TO WS-FLAG
              END-IF
              DISPLAY "PREMIUM-FLAG=" WS-FLAG
           END-IF
           CLOSE IN-FILE
           STOP RUN.
