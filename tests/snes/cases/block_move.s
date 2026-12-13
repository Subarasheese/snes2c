; quirk: MVN and MVP copy blocks within work RAM (bank $7E), the count in A, the addresses in X and Y; the banks
; quirk: they leave in DB
; frames: 60
; forbid-c: core_(table_)?call\(

case_init:
        rep #$30
        .a16
        .i16
        ldx #$0000
.fill:  txa
        sta WORK,x
        inx
        inx
        cpx #$0040
        bne .fill
        sep #$20
        .a8
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda #$001F
        ldx #WORK
        ldy #WORK+$40
        mvn $7E,$7E
        lda #$000F
        ldx #WORK+$4F
        ldy #WORK+$7F
        mvp $7E,$7E
        phk
        plb
        lda WORK+$70
        clc
        adc FRAMES
        sta WORK
        adc STATE
        sta STATE
        sep #$20
        .a8
        rts

case_nmi:
        rts
