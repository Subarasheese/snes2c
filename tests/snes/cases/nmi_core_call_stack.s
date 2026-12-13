; quirk: the NMI handler calls code the core runs (code in work RAM whose operand the game writes again), and that
; quirk: code pushes a long address and jumps there by RTL: the core's pushes go where the console's would, below the
; quirk: S the interrupted code had, not below an S the handler's C does not know
; frames: 90
; expect-c: core_call\(0x7E2000u
; expect-c: interrupt_stack\(\)
; expect-c: stack_set\(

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
        rts

case_nmi:
        lda FRAMES
        and #$07
        sta f:$7E2000+ram_operand-ram_routine
        jsl $7E2000
        rts

ram_routine:                    ; copied to $7E2000
        lda STATE
        clc
        db $69                  ; adc #imm, its operand written by case_nmi
ram_operand:
        db $01
        sta STATE
        lda #$7E
        pha
        rep #$20
        .a16
        lda #$2000+ram_tail-ram_routine-1
        pha
        sep #$20
        .a8
        rtl                     ; to ram_tail, by the address pushed
ram_tail:
        lda STATE+1
        eor #$05
        sta STATE+1
        rtl
ram_routine_end:
