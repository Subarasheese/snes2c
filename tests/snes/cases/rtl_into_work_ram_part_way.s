; quirk: a routine that pushes DB, then a bank of work RAM and an address it computes, and jumps there by RTL: into
; quirk: a run of stores copied to work RAM, entered part way, which ends the routine (PLB, RTL): each instruction of
; quirk: the run is a case of the C's switch, which falls through into the next
; frames: 90
; expect-c: switch \(
; forbid-c: core_(table_)?call\(
; expect-c: case 0x7E2003u:\s*\w+ = a;\s*case 0x7E2006u:
; forbid-c: unk_7E0107 = a;[\s\S]*unk_7E0107 = a;

case_init:
        rep #$30
        .a16
        .i16
        lda #ram_run_end-ram_run-1
        ldx #ram_run
        ldy #$2000
        mvn $00,$7E
        phk
        plb
        sep #$20
        .a8
        rts

case_frame:
        jsl clear_some
        lda WORK
        clc
        adc WORK+7
        sta STATE
        rts

clear_some:                     ; stores FRAMES in WORK+7-n .. WORK+7, n from FRAMES
        .a8
        phb
        lda #$7E
        pha
        rep #$20
        .a16
        lda FRAMES
        and #$0007
        sta WORK+$20
        asl a
        clc
        adc WORK+$20                ; 3 * n: the stores skipped
        adc #$2000-1
        pha
        sep #$20
        .a8
        lda FRAMES
        rtl                         ; to $7E:2000 + 3 * n

ram_run:                        ; copied to $7E2000
        sta a:WORK
        sta a:WORK+1
        sta a:WORK+2
        sta a:WORK+3
        sta a:WORK+4
        sta a:WORK+5
        sta a:WORK+6
        sta a:WORK+7
        rep #$20
        plb
        sep #$20
        rtl
ram_run_end:

case_nmi:
        rts
