       IDENTIFICATION DIVISION.
       PROGRAM-ID. DISCOUNT-CHECKER.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01 WS-AGE PIC 9(2) VALUE ZERO.
       01 WS-AMOUNT PIC 9(5) VALUE ZERO.
       PROCEDURE DIVISION.
           ACCEPT WS-AGE
           ACCEPT WS-AMOUNT
           IF WS-AGE >= 18
               DISPLAY "ADULT"
           ELSE
               DISPLAY "MINOR"
           END-IF
           IF WS-AMOUNT < 50000
               DISPLAY "STANDARD"
           ELSE
               DISPLAY "HIGH"
           END-IF
           STOP RUN.
