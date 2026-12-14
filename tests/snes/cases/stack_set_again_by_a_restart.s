; quirk: a main loop that sets S to a constant first thing (LDX; TXS), never returns, and now and then starts over
; quirk: from its own first instruction (JMP to it), setting S to the same constant again: both ways into the loop
; quirk: have the same stack, and the routine is C, not code the core runs
; frames: 150
; forbid-c: core_call\(

LAST        equ WORK+$10        ; the frame count the loop last saw

case_init:                      ; never returns: the loop below is the game's from here
        rep #$30
        .a16
        .i16
        ldx #$1FEF
        txs
        lda #$1234
        sta f:STATE
wait:
        lda f:FRAMES
        cmp f:LAST
        beq wait
        sta f:LAST
        pha
        lda f:STATE
        clc
        adc 1,s
        eor #$00A5
        sta f:STATE
        pla
        and #$003F
        bne wait
        jmp case_init

case_frame:
        rts

case_nmi:
        rts
