; quirk: JSR (table,X), a call through a table of handlers that come back to the caller
; frames: 120
; expect-c: switch \(
; forbid-c: core_(table_)?call\(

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
        jsr (handlers,x)
        lda STATE
        clc
        adc #$01
        sta STATE
        rts

handlers:
        dw handler_0, handler_1, handler_0, handler_1

handler_0:
        lda STATE+1
        eor #$81
        sta STATE+1
        rts
handler_1:
        lda STATE
        asl a
        sta STATE
        rts

case_nmi:
        rts
