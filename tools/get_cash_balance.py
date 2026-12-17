from ._models import AwareDatetime, MetricQuery


class Arguments(MetricQuery):
    as_of: AwareDatetime


async def execute(runtime, args: Arguments):
    return await runtime.business("get_cash_balance", args.model_dump(mode="json"))
