; quirk: a table call: JSL to a routine that pulls its return address, reads the word at the index A gives in the
; quirk: table that follows the JSL, and jumps there (JML [dp]); the handler's RTL goes back to the JSL's caller
; frames: 120
; expect-c: core_table_call\(0x008099u.*, stack_pointer\);

case_init:
        rts

case_nmi:
        rts

case_frame:
        lda FRAMES
        and #$03
        jsl dispatch
        dw handler_0, handler_1, handler_2, handler_1
        ; (never here: the handlers return to case_frame's caller)

dispatch:                       ; A: the entry number; the table is after the JSL
        rep #$30
        .a16
        .i16
        and #$00FF
        asl a
        sta z:$10
        pla                     ; the return address: the JSL's last byte
        sec
        adc z:$10               ; + 1 + 2 * A: the entry
        sta z:$10
        sep #$20
        .a8
        pla                     ; its bank
        sta z:$12
        ldy #$0000
        rep #$20
        .a16
        lda [$10],y
        sta z:$10
        sep #$20
        .a8
        jml [$0010]

handler_0:
        lda STATE
        inc a
        sta STATE
        rts
handler_1:
        lda STATE+1
        eor #$C3
        sta STATE+1
        rts
handler_2:
        lda STATE
        clc
        adc #$10
        sta STATE
        rts
