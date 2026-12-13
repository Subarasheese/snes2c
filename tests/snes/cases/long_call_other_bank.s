; quirk: JSL to code in another bank, which sets DB to its own bank (PHK PLB) to read its table, and RTL back with
; quirk: DB put back (PHB ... PLB)
; frames: 90
; expect-c: rom_01800B
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        lda FRAMES
        and #$07
        jsl far_lookup
        clc
        adc STATE
        sta STATE
        rts

case_nmi:
        rts

        org $018000
far_lookup:
        phb
        phk
        plb
        rep #$10
        .i16
        tax
        lda far_table,x              ; bank $01's table, DB $01
        plb
        rtl

far_table:
        db $11, $22, $33, $44, $55, $66, $77, $88
