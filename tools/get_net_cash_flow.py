from ._models import CashFlowArguments as Arguments


async def execute(runtime, args: Arguments):
    return await runtime.business("get_net_cash_flow", args.model_dump(mode="json"))
