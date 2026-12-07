module skid_mux #(
    parameter DATA_W = 32
) (
    input  logic              valid_i,
    input  logic              bypass_sel_i,
    input  logic [DATA_W-1:0] lane_a_i,
    input  logic [DATA_W-1:0] lane_b_i,
    output logic [DATA_W-1:0] lane_out_o
);

    always_comb begin
        if (valid_i) begin
            lane_out_o = bypass_sel_i ? lane_b_i : lane_a_i;
        end else begin
            lane_out_o = '0;
        end
    end

endmodule
