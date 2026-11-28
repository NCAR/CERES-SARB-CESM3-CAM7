#include <mpi.h>
#include <netcdf.h>
#include <netcdf_par.h>
#include <stdio.h>

static void check(int error, const char *operation)
{
    if (error != NC_NOERR) {
        fprintf(stderr, "%s: %s\n", operation, nc_strerror(error));
        MPI_Abort(MPI_COMM_WORLD, 1);
    }
}

int main(int argc, char **argv)
{
    int rank, count, hostname_length;
    char hostname[MPI_MAX_PROCESSOR_NAME];
    int file, dimension, variable, read_value;

    MPI_Init(&argc, &argv);
    if (argc != 2) {
        MPI_Abort(MPI_COMM_WORLD, 2);
    }
    MPI_Comm_rank(MPI_COMM_WORLD, &rank);
    MPI_Comm_size(MPI_COMM_WORLD, &count);
    MPI_Get_processor_name(hostname, &hostname_length);

    check(nc_create_par(argv[1], NC_NETCDF4 | NC_CLOBBER, MPI_COMM_WORLD, MPI_INFO_NULL, &file), "nc_create_par");
    check(nc_def_dim(file, "rank", (size_t)count, &dimension), "nc_def_dim");
    check(nc_def_var(file, "mpi_rank", NC_INT, 1, &dimension, &variable), "nc_def_var");
    check(nc_enddef(file), "nc_enddef");
    check(nc_var_par_access(file, variable, NC_COLLECTIVE), "nc_var_par_access");
    size_t index = (size_t)rank;
    check(nc_put_var1_int(file, variable, &index, &rank), "nc_put_var1_int");
    check(nc_close(file), "nc_close");

    check(nc_open_par(argv[1], NC_NOWRITE, MPI_COMM_WORLD, MPI_INFO_NULL, &file), "nc_open_par");
    check(nc_inq_varid(file, "mpi_rank", &variable), "nc_inq_varid");
    check(nc_var_par_access(file, variable, NC_COLLECTIVE), "nc_var_par_access");
    check(nc_get_var1_int(file, variable, &index, &read_value), "nc_get_var1_int");
    check(nc_close(file), "nc_close");
    if (read_value != rank) {
        fprintf(stderr, "Rank %d read %d from the parallel NetCDF probe\n", rank, read_value);
        MPI_Abort(MPI_COMM_WORLD, 3);
    }
    printf("rank=%d host=%s\n", rank, hostname);
    MPI_Finalize();
    return 0;
}
