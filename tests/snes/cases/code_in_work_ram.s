; quirk: code the game copies into work RAM (MVN) and calls there (JSL $7E2000): it runs from the bytes the
; quirk: reference saw it run, and its call hands over only the registers it reads
; frames: 90
; expect-c: void sub_7E2000\(
; forbid-c: core_call\(

case_init:
        rep #$30
        .a16
        .i16
        lda #ram_routine_end-ram_routine-1
        ldx #ram_routine
        ldy #$2000
        mvn $00,$7E
        phk
        plb
        sep #$20
        .a8
        rts

case_frame:
        lda FRAMES
        jsl $7E2000
        rts

case_nmi:
        rts

ram_routine:                    ; copied to $7E2000 (it uses no address of its own)
        rep #$20
        .a16
        and #$000F
        clc
        adc STATE
        sta STATE
        sep #$20
        .a8
        rtl
ram_routine_end:
