; quirk: a routine called by JSR that, when a RAM word holds an address, clears it, drops its own return address
; quirk: (PLX) and pushes that address less one (DEA; PHA): its RTS goes there, code of its caller's that the caller
; quirk: then runs instead of what follows the JSR, and returns for it
; frames: 90
; forbid-c: core_call\(

RESUME      equ WORK+$10        ; where the caller goes on instead, when set
SEEN        equ WORK+$12

case_init:
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        stz SEEN
        jsr caller
        lda SEEN
        clc
        adc f:STATE
        sta f:STATE
        sep #$20
        .a8
        rts

caller:
        .a16
        lda f:FRAMES
        and #$0003
        bne plain
        lda #(elsewhere-$100)   ; (computed: one frame in four)
        clc
        adc #$0100
        sta RESUME
plain:
        jsr check
        lda #$0001              ; (skipped when check goes to RESUME)
        sta SEEN
        rts
elsewhere:
        lda #$0005
        sta SEEN
        rts

check:
        lda RESUME
        beq done
        stz RESUME
        plx
        dea
        pha
done:
        rts
