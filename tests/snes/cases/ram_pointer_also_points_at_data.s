; quirk: a jump through a word in RAM (JMP ($0012)) that other code also uses as a pointer to a table of data
; quirk: (LDA ($12),Y): the table's address, stored there too, is no target, since its bytes do not read as code
; quirk: (a BRK on the way); only the handlers' addresses are
; frames: 90
; expect-c: switch \(
; forbid-c: sub_00C000
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        jsr read_table
        lda f:FRAMES
        and #$0001
        beq even
        lda #handler_odd
        bra go
even:
        lda #handler_even
go:
        sta $12
        jsr dispatch
        sep #$30
        .a8
        .i8
        rts

dispatch:
        .a16
        jmp ($0012)

handler_odd:
        lda f:STATE
        inc a
        sta f:STATE
        rts

handler_even:
        lda f:STATE
        eor #$0101
        sta f:STATE
        rts

read_table:                     ; the same word as a pointer to data
        lda #table
        sta $12
        ldy #$0002
        lda ($12),y
        clc
        adc f:WORK
        sta f:WORK
        rts

case_nmi:
        rts

        org $00C000
table:
        db $10, $20, $00, $00, $30, $40, $00, $00
