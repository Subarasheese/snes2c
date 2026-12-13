; quirk: a routine that jumps through a table its caller's Y indexes by pushing the entry and returning (LDA table,Y;
; quirk: PHA; RTS): the RTS takes back what the routine pushed, so each target starts where the routine started, and
; quirk: returns for it
; frames: 90
; expect-c: switch \(
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda FRAMES
        and #$0003
        asl a
        tay
        jsr dispatch
        lda FRAMES
        inc a
        and #$0003
        asl a
        tay
        jsr dispatch
        sep #$20
        .a8
        rts

dispatch:                       ; Y: twice the handler's number
        .a16
        lda handlers,y
        pha
        rts

handlers:
        dw handler_0-1, handler_1-1, handler_2-1, handler_3-1

handler_0:
        inc STATE
        rts
handler_1:
        lda STATE
        clc
        adc #$0011
        sta STATE
        rts
handler_2:
        lda STATE
        eor #$0300
        sta STATE
        rts
handler_3:
        asl STATE
        rts

case_nmi:
        rts
