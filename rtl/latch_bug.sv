module latch_bug #(
    parameter DATA_W = 16
) (
    input  logic              load_en,
    input  logic              bypass_sel,
    input  logic [DATA_W-1:0] data_in,
    input  logic [DATA_W-1:0] bypass_in,
    output logic [DATA_W-1:0] data_out
);
    always_comb begin
        if (load_en) begin
            data_out = bypass_sel ? bypass_in : data_in;
        end
    end
endmodule
