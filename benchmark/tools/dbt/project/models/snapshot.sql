select * from read_parquet('{{ var("batch_dir") }}/snapshot.parquet')
