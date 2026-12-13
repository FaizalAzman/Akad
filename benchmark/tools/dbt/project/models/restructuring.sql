select * from read_parquet('{{ var("batch_dir") }}/restructuring.parquet')
