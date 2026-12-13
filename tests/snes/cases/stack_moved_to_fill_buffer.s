; quirk: a routine that saves S in a scratch word of the direct page (TSC; STA $10), points S at a buffer, fills
; quirk: it with pushes in a loop, puts S back from the scratch word (LDA $10; TCS) and returns with RTL: an ordinary
; quirk: return, not a jump through the pushed bytes; other code keeps a pointer in the same scratch word, whose
; quirk: bytes are the long address of a routine nothing calls (it stays out of the program)
; frames: 90
; forbid-c: sub_01A000
; forbid-c: switch \(

case_init:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda #decoy_pointer-1        ; the scratch word holding something else first
        sta $10
        jsr other_code
        jsl fill_buffer
        lda f:WORK+$40
        clc
        adc f:WORK+$3A
        sta f:STATE
        sep #$30
        .a8
        .i8
        rts

other_code:
        .a16
        lda $10
        sta f:WORK+$60
        rts

case_nmi:
        rts

decoy_pointer:
        dl decoy-1

        org $018000
fill_buffer:                    ; WORK+$3A..WORK+$41 from the frame count, by pushes in a loop
        .a16
        .i16
        tsc
        sta $10
        lda #WORK+$41
        tcs
        ldx #$0004
        lda f:FRAMES
fill:
        pha
        eor #$5555
        dex
        bne fill
        lda $10
        tcs
        rtl

        org $01A000
decoy:                          ; never called
        .a16
        lda #$1234
        sta f:STATE
        rtl
