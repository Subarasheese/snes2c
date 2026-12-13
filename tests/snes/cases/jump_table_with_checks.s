; quirk: JMP (table,X) through a table of handlers, its index worked out from the state; with --checks the C stops
; quirk: at an index past the table
; frames: 120
; checks: on
; expect-c: switch \(
; expect-c: invalid_jump\(

case_init:
        rts

case_frame:
        rep #$20
        .a16
        lda FRAMES
        and #$0003
        asl a
        tax
        sep #$20
        .a8
        jmp (handlers,x)

handlers:
        dw handler_0, handler_1, handler_2, handler_3

handler_0:
        inc STATE
        rts
handler_1:
        lda STATE
        eor #$33
        sta STATE
        rts
handler_2:
        dec STATE+1
        rts
handler_3:
        lda STATE+1
        clc
        adc #$05
        sta STATE+1
        rts

case_nmi:
        rts
