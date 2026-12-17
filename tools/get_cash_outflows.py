from ._models import CashFlowArguments as Arguments


async def execute(runtime, args: Arguments):
    return await runtime.business("get_cash_outflows", args.model_dump(mode="json"))
