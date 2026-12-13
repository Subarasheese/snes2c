; quirk: a routine that jumps through a table its caller's A indexes, an entry counted from 1 (DEC, ASL, TAX,
; quirk: LDA long table,X, STA, JMP (abs)): the index 2 * A - 2, a 16-bit register, starts the table where it is, not
; quirk: past the end of its bank
; frames: 90
; expect-c: switch \(
; forbid-c: core_(table_)?call\(

POINTER     equ $0010

case_init:
        rep #$20
        .a16
        ldx #$0000
.fill:  txa
        and #$0003
        inc a
        sta WORK,x                  ; the slots' kinds, 1 to 4
        inx
        inx
        cpx #$000A
        bne .fill
        sep #$20
        .a8
        rts

case_frame:
        rep #$30
        .a16
        .i16
        ldx #$0000
.each:  lda WORK,x                   ; the slot's kind: the table's entry, counted from 1
        beq .next
        and #$007F
        phx
        jsr dispatch
        plx
.next:  inx
        inx
        cpx #$000A
        bne .each
        lda FRAMES
        and #$0006
        tax
        lda WORK,x
        and #$0003
        inc a
        sta WORK,x                  ; (a slot's kind changes each frame)
        sep #$20
        .a8
        rts

dispatch:
        .a16
        dec a
        phx
        asl a
        tax
        lda f:handlers,x
        plx
        sta POINTER
        jmp (POINTER)

handlers:
        dw handler_0, handler_1, handler_2, handler_3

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
