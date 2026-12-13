; quirk: a routine that pulls its own return address (PLA PLA, or PLX in 16 bits) and returns: its RTS goes back to
; quirk: its caller's caller, and the code after its call does not run
; frames: 120
; expect-c: left_caller

case_init:
        rts

case_frame:
        jsr level_one
        rep #$20
        .a16
        inc WORK+4
        sep #$20
        .a8
        rts

level_one:
        rep #$20
        .a16
        inc WORK
        sep #$20
        .a8
        jsr maybe_leave
        rep #$20
        .a16
        inc WORK+2                  ; skipped on the frames maybe_leave drops its return address
        sep #$20
        .a8
        rts

maybe_leave:
        lda FRAMES
        and #$03
        bne .stay
        rep #$10
        .i16
        plx                         ; its own return address, dropped
        rts
.stay:
        rep #$20
        .a16
        lda STATE
        adc WORK
        adc WORK+2
        adc WORK+4
        sta STATE
        sep #$20
        .a8
        rts

case_nmi:
        rts
