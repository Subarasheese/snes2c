; quirk: a routine with 8-bit index registers that pulls its return address (PLY; PLY), then pushes D and X into
; quirk: those bytes and the next and pulls them back crossed (PHD; PHX; PLD; PLX: D and X swapped) before it returns
; quirk: past its caller: the C writes those bytes of its return address, which must be C it can compile
; frames: 90
; expect-c: return_address = \(return_address &

case_init:
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda f:FRAMES
        asl a
        ora #$0100
        tax
        jsr outer
        lda f:STATE
        inc a
        sta f:STATE
        sep #$30
        .a8
        .i8
        rts

outer:
        .a16
        .i16
        jsr inner               ; (inner returns past outer)
        lda #$BEEF
        sta f:STATE
        rts

inner:                          ; returns to case_frame, with D as it came
        .a16
        sep #$10
        .i8
        ply
        ply
        phd
        phx
        pld                     ; D = X
        plx                     ; X = the D it had
        tdc
        clc
        adc f:STATE
        eor #$5A5A
        sta f:STATE
        txa
        tcd
        rep #$10
        .i16
        rts
