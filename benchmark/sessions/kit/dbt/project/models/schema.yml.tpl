version: 2

models:
  - name: {TABLE}
    data_tests:
      - dbt_utils.expression_is_true:
          name: RI_00
          arguments:
            expression: "period is not null"
          config:
            where: "period >= date '2000-01-01'"
