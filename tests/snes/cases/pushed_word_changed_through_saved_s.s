; quirk: a routine that pushes a word, stores the address of that word (TSC; INA; STA) and calls another routine,
; quirk: which changes the word through the stored address; the first then pulls it: what it pulls is what the
; quirk: other wrote, since its stack is the console's memory for whoever has its address
; frames: 90
; forbid-c: core_call\(

WHERE       equ WORK+$10        ; the address of the word pushed

case_init:
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda f:FRAMES
        pha
        tsc
        ina
        sta WHERE
        jsr change
        pla                     ; (not what was pushed)
        clc
        adc f:STATE
        sta f:STATE
        sep #$20
        .a8
        rts

change:
        .a16
        .i16
        ldy WHERE
        lda $0000,y
        asl a
        eor #$1234
        sta $0000,y
        rts
