from ._models import BalanceArguments as Arguments


async def execute(runtime, args: Arguments):
    return await runtime.business("get_customer_balances", args.model_dump(mode="json"))
