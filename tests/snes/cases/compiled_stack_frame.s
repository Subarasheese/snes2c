; quirk: a C compiler's calling convention: arguments pushed (PEA, PHA), a frame of locals made by moving S (TSC,
; quirk: SEC, SBC, TCS), arguments and locals read relative to S (LDA n,S), and the caller taking its arguments
; quirk: back (TSC, CLC, ADC, TCS)
; frames: 90
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda FRAMES
        pha
        pea $0011
        jsr add_scaled
        tay
        tsc
        clc
        adc #$0004
        tcs
        tya
        clc
        adc STATE
        sta STATE
        sep #$20
        .a8
        rts

add_scaled:                     ; (a, b) on the stack: returns 3 * b + a, with two locals
        .a16
        tsc
        sec
        sbc #$0004
        tcs
        lda 9,s                     ; b: past the two locals and the return address
        asl a
        sta 1,s                     ; local: 2 * b
        clc
        adc 9,s
        sta 3,s                     ; local: 3 * b
        lda 7,s                     ; a
        clc
        adc 3,s
        tax
        tsc
        clc
        adc #$0004
        tcs
        txa
        rts

case_nmi:
        rts
