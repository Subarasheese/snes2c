; quirk: call tables one after another (JSR (table,X) for each), the last one short and followed by code that the
; quirk: first table's entry 0 calls. The last table's index comes from the multiplier, a value no writer gives, so
; quirk: it is read on past its end, where the code's first bytes (LDA #$90) make an address of code ($90A9):
; quirk: the entry into the code after the tables is still a call target
; frames: 90
; expect-c: switch \(
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        rep #$10
        .i16
        sep #$20
        .a8
        lda FRAMES
        and #$03
        asl a
        tax
        jsr (table_a,x)
        lda FRAMES
        lsr a
        and #$01
        sta $4202
        lda #$02
        sta $4203               ; the product, 0 or 2: the index
        nop
        nop
        nop
        nop
        lda $4216
        sta $36
        ldx $36
        jsr (table_c,x)
        sep #$30
        .i8
        rts

case_nmi:
        rts

table_a:
        dw after_tables, handler_1, handler_2, handler_3
table_c:
        dw handler_4, handler_5
after_tables:                   ; code right after the last table (bytes the table read on past its end would take)
        lda #$90
        eor STATE
        sta STATE
        rts
handler_1:
        inc STATE
        rts
handler_2:
        dec STATE
        rts
handler_3:
        lda STATE
        asl a
        sta STATE
        rts
handler_4:
        lda STATE
        clc
        adc #$03
        sta STATE
        rts
handler_5:
        lda STATE
        lsr a
        sta STATE
        rts

        org $0090A9             ; code at the address the bytes after the tables make (never called)
        lda STATE
        rts
