; quirk: PHP, then REP and SEP that change the widths, then PLP: the widths after the PLP are those before the PHP,
; quirk: whatever way the code took in between
; frames: 90
; expect-c: unk_7E0100 = 0x102u;

case_init:
        rts

case_frame:
        php
        lda FRAMES
        and #$01
        beq .narrow
        rep #$30
        .a16
        .i16
        lda STATE
        adc #$1111
        sta STATE
        bra .back
.narrow:
        sep #$30
        .a8
        .i8
        lda STATE
        eor #$5A
        sta STATE
.back:
        plp
        .a8
        .i16
        lda #$F0                    ; one byte: the PLP gave back 8-bit A
        ldx #$0102                  ; two bytes: and 16-bit X
        stx WORK
        sta WORK+2
        rts

case_nmi:
        rts
