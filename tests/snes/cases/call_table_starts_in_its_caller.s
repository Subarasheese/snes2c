; quirk: a call through a table (JSR (table,X)) whose address is that of its routine's last two instructions, the
; quirk: entries following them: X is never 0, and entry 0, those instructions' bytes, is no address of code.
; quirk: The decompiler reads no target there: the core runs the entry taken, and the routine that calls is C
; frames: 90
; expect-c: core_jump\(
; forbid-c: core_call\(

case_init:
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda f:FRAMES
        and #$0001
        ina
        asl a
        tax                     ; 2 or 4
        beq done
        lda f:FRAMES
        jsr (table,x)
        clc
        adc f:STATE
        sta f:STATE
done:
        sep #$20
        .a8
table:
        nop                     ; (entry 0 of the table: these two bytes)
        rts
        dw first, second

first:
        .a16
        eor #$00FF
        rts
second:
        asl a
        ina
        rts
