; quirk: code in work RAM whose operand the game writes again before each call (the immediate of its ADC): the
; quirk: C runs it from the bytes it has each time, not from the bytes it had first
; frames: 90
; expect-c: core_call\(0x7E2000u
; forbid-c: void sub_7E2000\(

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
        and #$07
        sta f:$7E2000+ram_operand-ram_routine
        jsl $7E2000
        rts

case_nmi:
        rts

ram_routine:                    ; copied to $7E2000
        lda STATE
        clc
        db $69                  ; adc #imm, its operand written by case_frame
ram_operand:
        db $01
        sta STATE
        rtl
ram_routine_end:
